import base64
import json
import logging
import os

import re
from datetime import datetime, timedelta
from django.shortcuts import render, redirect
import requests
from .forms import PaymentForm
from django.http import HttpResponseBadRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.response import Response



from .models import Payment

logger = logging.getLogger(__name__)
MPESA_CONSUMER_KEY = os.getenv("MPESA_CONSUMER_KEY")
MPESA_CONSUMER_SECRET = os.getenv("MPESA_CONSUMER_SECRET")
MPESA_SHORTCODE = os.getenv("MPESA_SHORTCODE")
MPESA_PASSKEY = os.getenv("MPESA_PASSKEY")
MPESA_CALLBACK_URL = os.getenv("MPESA_CALLBACK_URL")
MPESA_BASE_URL = os.getenv("MPESA_BASE_URL", "https://sandbox.safaricom.co.ke")
RETRY_COOLDOWN = timedelta(minutes=2)


def format_phone_number(phone):
    digits = re.sub(r"\D", "", str(phone or ""))
    if re.fullmatch(r"0[17]\d{8}", digits):
        return "254" + digits[1:]
    if re.fullmatch(r"254[17]\d{8}", digits):
        return digits
    raise ValueError("Enter a valid Kenyan M-Pesa number, e.g. 0712345678.")


def _daraja_configured():
    return all([MPESA_CONSUMER_KEY, MPESA_CONSUMER_SECRET, MPESA_SHORTCODE, MPESA_PASSKEY, MPESA_CALLBACK_URL])


def generate_access_token():
    credentials = base64.b64encode(f"{MPESA_CONSUMER_KEY}:{MPESA_CONSUMER_SECRET}".encode()).decode()
    response = requests.get(
        f"{MPESA_BASE_URL}/oauth/v1/generate?grant_type=client_credentials",
        headers={"Authorization": f"Basic {credentials}"}, timeout=20,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def daraja_password():
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    raw = f"{MPESA_SHORTCODE}{MPESA_PASSKEY}{timestamp}"
    return base64.b64encode(raw.encode()).decode(), timestamp

def payment_view(request):
    if request.method == "POST":
        form = PaymentForm(request.POST)
        if form.is_valid():
            try:
                phone = format_phone_number(form.cleaned_data["phone_number"])
                amount = form.cleaned_data["amount"]
                response = initiate_stk_push(phone, amount)
                print(response)

                if response.get("ResponseCode") == "0":
                    checkout_request_id = response["CheckoutRequestID"]
                    return render(request, "pending.html", {"checkout_request_id": checkout_request_id})
                else:
                    error_message = response.get("errorMessage", "Failed to send STK push. Please try again.")
                    return render(request, "payment_form.html", {"form": form, "error_message": error_message})

            except ValueError as e:
                return render(request, "payment_form.html", {"form": form, "error_message": str(e)})
            except Exception as e:
                return render(request, "payment_form.html", {"form": form, "error_message": f"An unexpected error occurred: {str(e)}"})

    else:
        form = PaymentForm()

    return render(request, "payment_form.html", {"form": form})


def initiate_stk_push(phone, amount, account_reference="Payment"):
    if not _daraja_configured():
        raise RuntimeError("M-Pesa credentials and callback URL are not configured on the server.")
    token = generate_access_token()
    password, timestamp = daraja_password()
    payload = {
        "BusinessShortCode": MPESA_SHORTCODE,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": int(amount),
        "PartyA": phone,
        "PartyB": MPESA_SHORTCODE,
        "PhoneNumber": phone,
        "CallBackURL": MPESA_CALLBACK_URL,
        "AccountReference": "Payment",
        "TransactionDesc": "Payment",

        
    }
    response = requests.post(
        f"{MPESA_BASE_URL}/mpesa/stkpush/v1/processrequest", json=payload,
        headers={"Authorization": f"Bearer {token}"}, timeout=25,
    )
    response.raise_for_status()
    return response.json()


def query_stk_push(checkout_id):
    if not _daraja_configured():
        raise RuntimeError("M-Pesa credentials are not configured.")
    token = generate_access_token()
    password, timestamp = daraja_password()
    payload = {
        "BusinessShortCode": MPESA_SHORTCODE,
        "Password": password,
        "Timestamp": timestamp,
        "CheckoutRequestID": checkout_id,
    }
    response = requests.post(
        f"{MPESA_BASE_URL}/mpesa/stkpushquery/v1/query", json=payload,
        headers={"Authorization": f"Bearer {token}"}, timeout=25,
    )
    response.raise_for_status()
    return response.json()


def finalize_payment(checkout_id, result_code, metadata=None):
    metadata = metadata or {}
    with transaction.atomic():
        payment = Payment.objects.select_for_update().select_related("booking").filter(checkout_request_id=checkout_id).first()
        if payment is None:
            return None
        if payment.status != Payment.StatusChoices.PENDING:
            receipt = metadata.get("MpesaReceiptNumber")
            if receipt and not payment.mpesa_receipt_number:
                payment.mpesa_receipt_number = receipt
                payment.save(update_fields=["mpesa_receipt_number", "updated_at"])
            return payment
        if int(result_code) == 0:
            paid_amount = metadata.get("Amount")
            if paid_amount is not None and int(float(paid_amount)) != int(payment.amount):
                logger.error("M-Pesa amount mismatch for checkout %s", checkout_id)
                return payment
            payment.status = Payment.StatusChoices.COMPLETED
            payment.mpesa_receipt_number = metadata.get("MpesaReceiptNumber")
            payment.booking.payment_status = Booking.PaymentStatus.PAID
            payment.booking.save(update_fields=["payment_status"])
        elif int(result_code) == 1032:
            payment.status = Payment.StatusChoices.CANCELED
            payment.booking.payment_status = Booking.PaymentStatus.FAILED
            payment.booking.save(update_fields=["payment_status"])
        else:
            payment.status = Payment.StatusChoices.FAILED
            payment.booking.payment_status = Booking.PaymentStatus.FAILED
            payment.booking.save(update_fields=["payment_status"])
        payment.save()
        return payment


def payment_metadata(callback):
    items = callback.get("CallbackMetadata", {}).get("Item", [])
    return {item.get("Name"): item.get("Value") for item in items if item.get("Name")}


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def stk_push_view(request):
    try:
        booking = Booking.objects.get(pk=request.data.get("booking_id"), user=request.user)
        phone = format_phone_number(request.data.get("phone"))
    except Booking.DoesNotExist:
        return Response({"error": "Booking not found."}, status=status.HTTP_404_NOT_FOUND)
    except ValueError as error:
        return Response({"error": str(error)}, status=status.HTTP_400_BAD_REQUEST)
    if booking.payment_status == Booking.PaymentStatus.PAID:
        return Response({"error": "This booking has already been paid."}, status=status.HTTP_409_CONFLICT)
    if booking.room.currency not in {"KSH", "KES"}:
        return Response({"error": "This room must be priced in Kenyan Shillings before M-Pesa payment can be accepted."}, status=status.HTTP_400_BAD_REQUEST)
    if booking.payments.filter(status=Payment.StatusChoices.PENDING, created_at__gte=timezone.now() - RETRY_COOLDOWN).exists():
        return Response({"error": "An M-Pesa prompt was recently sent. Check your phone."}, status=status.HTTP_409_CONFLICT)
    try:
        result = initiate_stk_push(phone, int(booking.total_price), f"ZARA-{booking.id}")
    except (requests.RequestException, RuntimeError, KeyError) as error:
        logger.exception("Unable to initiate M-Pesa payment")
        return Response({"error": str(error)}, status=status.HTTP_502_BAD_GATEWAY)
    if result.get("ResponseCode") != "0" or not result.get("CheckoutRequestID"):
        return Response({"error": result.get("errorMessage") or result.get("ResponseDescription") or "M-Pesa did not accept the request."}, status=status.HTTP_502_BAD_GATEWAY)
    payment = Payment.objects.create(
        booking=booking, phone_number=phone, amount=booking.total_price,
        checkout_request_id=result["CheckoutRequestID"],
        merchant_request_id=result.get("MerchantRequestID"),
        status=Payment.StatusChoices.PENDING,
    )
    return Response({"payment_id": payment.id, "checkout_request_id": payment.checkout_request_id, "status": payment.status}, status=status.HTTP_201_CREATED)


@csrf_exempt
def payment_callback(request):
    if request.method != "POST":
        return HttpResponseBadRequest("Only POST requests are allowed.")
    try:
        payload = json.loads(request.body or "{}")
        callback = payload["Body"]["stkCallback"]
        checkout_id = callback["CheckoutRequestID"]
        result_code = int(callback["ResultCode"])
        metadata = payment_metadata(callback)
        finalize_payment(checkout_id, result_code, metadata)
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Callback processed."})
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        logger.exception("Invalid M-Pesa callback")
        return HttpResponseBadRequest(f"Invalid callback payload: {error}")


def owned_payment(checkout_id, user):
    return Payment.objects.filter(checkout_request_id=checkout_id, booking__user=user).first()


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def payment_status(request, checkout_id):
    payment = owned_payment(checkout_id, request.user)
    if payment is None:
        return Response({"error": "Payment not found."}, status=status.HTTP_404_NOT_FOUND)
    return Response({"status": payment.status, "receipt": payment.mpesa_receipt_number, "booking_id": payment.booking_id})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def stk_status_view(request):
    checkout_id = request.data.get("checkout_request_id")
    if not checkout_id:
        return Response({"error": "checkout_request_id is required."}, status=status.HTTP_400_BAD_REQUEST)
    payment = owned_payment(checkout_id, request.user)
    if payment is None:
        return Response({"error": "Payment not found."}, status=status.HTTP_404_NOT_FOUND)
    if payment.status == Payment.StatusChoices.PENDING:
        try:
            result = query_stk_push(checkout_id)
            if "ResultCode" in result:
                metadata = result.get("CallbackMetadata", {}).get("Item", [])
                finalize_payment(checkout_id, int(result["ResultCode"]), {item.get("Name"): item.get("Value") for item in metadata})
        except (requests.RequestException, RuntimeError, KeyError):
            logger.exception("Unable to query M-Pesa status")
    payment.refresh_from_db()
    return Response({"status": payment.status, "receipt": payment.mpesa_receipt_number, "booking_id": payment.booking_id})