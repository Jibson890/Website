import hashlib
import hmac
import json
import logging
from decimal import Decimal, ROUND_HALF_UP

import razorpay
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .forms import RegisterForm, CheckoutForm
from .models import Product, Order, OrderItem

logger = logging.getLogger(__name__)


def _razorpay_client():
    if not settings.RAZORPAY_KEY_ID or not settings.RAZORPAY_KEY_SECRET:
        raise RuntimeError("Razorpay API keys are not configured on the server.")
    return razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))


def _amount_in_paise(amount):
    return int((Decimal(amount) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def home(request):
    products = Product.objects.filter(available=True)[:8]
    return render(request, 'shop/home.html', {'products': products})


def products(request):
    category = request.GET.get('category', '').strip()
    qs = Product.objects.filter(available=True)
    if category:
        qs = qs.filter(category__iexact=category)
    categories = Product.objects.filter(available=True).values_list('category', flat=True).distinct()
    return render(request, 'shop/products.html', {'products': qs, 'categories': categories, 'selected_category': category})


def search(request):
    query = request.GET.get('q', '').strip()
    results = Product.objects.filter(available=True)
    if query:
        results = results.filter(name__icontains=query) | results.filter(category__icontains=query)
    return render(request, 'shop/search.html', {'products': results.distinct(), 'query': query})


def add_to_cart(request, product_id):
    if request.method != 'POST':
        return redirect('products')
    product = get_object_or_404(Product, pk=product_id, available=True)
    cart = request.session.get('cart', {})
    key = str(product_id)
    cart[key] = min(int(cart.get(key, 0)) + 1, 99)
    request.session['cart'] = cart
    messages.success(request, f'{product.name} added to your cart.')
    return redirect(request.META.get('HTTP_REFERER', 'products'))


def cart(request):
    cart_data = request.session.get('cart', {})
    items, total = [], Decimal('0.00')
    for product_id, quantity in cart_data.items():
        product = Product.objects.filter(pk=product_id, available=True).first()
        if product:
            quantity = max(1, min(int(quantity), 99))
            line_total = product.price * quantity
            items.append({'product': product, 'quantity': quantity, 'line_total': line_total})
            total += line_total
    return render(request, 'shop/cart.html', {'items': items, 'total': total})


def remove_from_cart(request, product_id):
    if request.method == 'POST':
        cart_data = request.session.get('cart', {})
        cart_data.pop(str(product_id), None)
        request.session['cart'] = cart_data
        messages.info(request, 'Item removed from cart.')
    return redirect('cart')


@login_required
def checkout(request):
    cart_data = request.session.get('cart', {})
    products_in_cart = []
    total = Decimal('0.00')
    for product_id, quantity in cart_data.items():
        product = Product.objects.filter(pk=product_id, available=True).first()
        if product:
            quantity = max(1, min(int(quantity), 99))
            products_in_cart.append((product, quantity))
            total += product.price * quantity
    if not products_in_cart:
        messages.warning(request, 'Your cart is empty.')
        return redirect('cart')

    if request.method == 'POST':
        form = CheckoutForm(request.POST)
        if form.is_valid():
            payment_method = form.cleaned_data['payment_method']
            if payment_method == 'ONLINE' and (
                not settings.RAZORPAY_KEY_ID or not settings.RAZORPAY_KEY_SECRET
            ):
                form.add_error(None, "Online payment is not configured yet. Please choose Cash on Delivery or try later.")
            else:
                with transaction.atomic():
                    order = Order.objects.create(
                        user=request.user,
                        full_name=form.cleaned_data['full_name'],
                        email=form.cleaned_data['email'],
                        phone=form.cleaned_data['phone'],
                        address=form.cleaned_data['address'],
                        total=total,
                        payment_method=payment_method,
                        payment_status='PENDING',
                        status='PLACED',
                    )
                    for product, quantity in products_in_cart:
                        OrderItem.objects.create(
                            order=order, product=product, product_name=product.name,
                            price=product.price, quantity=quantity
                        )

                if payment_method == 'COD':
                    request.session['cart'] = {}
                    messages.success(request, 'Your order has been placed with Cash on Delivery.')
                    return redirect('order_detail', order_id=order.pk)

                try:
                    rp_order = _razorpay_client().order.create(data={
                        "amount": _amount_in_paise(order.total),
                        "currency": "INR",
                        "receipt": f"shop_order_{order.pk}",
                        "notes": {"django_order_id": str(order.pk), "customer": str(request.user.pk)},
                    })
                    order.razorpay_order_id = rp_order['id']
                    order.save(update_fields=['razorpay_order_id'])
                    return render(request, 'shop/razorpay_payment.html', {
                        'order': order,
                        'razorpay_order_id': rp_order['id'],
                        'razorpay_key_id': settings.RAZORPAY_KEY_ID,
                        'amount_paise': _amount_in_paise(order.total),
                    })
                except Exception:
                    logger.exception("Could not create Razorpay order for Django order %s", order.pk)
                    order.payment_status = 'PAYMENT_INITIATION_FAILED'
                    order.save(update_fields=['payment_status'])
                    messages.error(request, 'Could not start online payment. Your order remains unpaid. Please retry or choose Cash on Delivery.')
                    return redirect('order_detail', order_id=order.pk)
    else:
        form = CheckoutForm(initial={
            'full_name': request.user.get_full_name() or request.user.username,
            'email': request.user.email,
            'payment_method': 'COD',
        })
    return render(request, 'shop/checkout.html', {'form': form, 'items': products_in_cart, 'total': total})


@login_required
@require_POST
def razorpay_payment_verify(request, order_id):
    order = get_object_or_404(Order, pk=order_id, user=request.user, payment_method='ONLINE')
    if order.payment_status == 'PAID':
        messages.info(request, 'This order is already paid.')
        return redirect('order_detail', order_id=order.pk)
    payment_id = request.POST.get('razorpay_payment_id', '').strip()
    signature = request.POST.get('razorpay_signature', '').strip()

    if not order.razorpay_order_id or not payment_id or not signature:
        messages.error(request, 'Payment details are incomplete. The order is not marked paid.')
        return redirect('order_detail', order_id=order.pk)

    try:
        client = _razorpay_client()
        # Verify using the Razorpay order ID stored on this server-side Order.
        client.utility.verify_payment_signature({
            'razorpay_order_id': order.razorpay_order_id,
            'razorpay_payment_id': payment_id,
            'razorpay_signature': signature,
        })
        payment = client.payment.fetch(payment_id)

        if payment.get('order_id') != order.razorpay_order_id:
            raise ValueError("Payment belongs to a different Razorpay order.")
        if int(payment.get('amount', -1)) != _amount_in_paise(order.total):
            raise ValueError("Payment amount does not match the Django order.")
        if payment.get('currency') != 'INR':
            raise ValueError("Payment currency does not match INR.")
        if payment.get('status') != 'captured':
            order.razorpay_payment_id = payment_id
            order.payment_status = payment.get('status', 'PENDING').upper()
            order.save(update_fields=['razorpay_payment_id', 'payment_status'])
            messages.warning(request, 'Payment is not captured yet. Your order has not been marked paid.')
            return redirect('order_detail', order_id=order.pk)

        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order.pk)
            if locked_order.payment_status != 'PAID':
                locked_order.razorpay_payment_id = payment_id
                locked_order.payment_status = 'PAID'
                locked_order.save(update_fields=['razorpay_payment_id', 'payment_status'])
        request.session['cart'] = {}
        messages.success(request, 'Payment verified successfully. Your order is paid.')
    except Exception:
        logger.exception("Razorpay verification failed for order %s", order.pk)
        messages.error(request, 'Payment could not be verified. Your order remains unpaid; contact support if money was deducted.')
    return redirect('order_detail', order_id=order.pk)


@login_required
def order_detail(request, order_id):
    order = get_object_or_404(Order.objects.prefetch_related('items'), pk=order_id, user=request.user)
    return render(request, 'shop/order_detail.html', {'order': order})


@csrf_exempt
@require_POST
def razorpay_webhook(request):
    # Razorpay sends the HMAC signature in this header. Verify the exact raw body.
    secret = settings.RAZORPAY_WEBHOOK_SECRET
    received_signature = request.headers.get('X-Razorpay-Signature', '')
    if not secret or not received_signature:
        return HttpResponseBadRequest("Webhook signature missing or not configured.")

    expected_signature = hmac.new(
        secret.encode('utf-8'), request.body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_signature, received_signature):
        return HttpResponseBadRequest("Invalid webhook signature.")

    try:
        event = json.loads(request.body.decode('utf-8'))
        event_name = event.get('event')
        payment_entity = event.get('payload', {}).get('payment', {}).get('entity', {})
        razorpay_order_id = payment_entity.get('order_id')
        payment_id = payment_entity.get('id')
        if not razorpay_order_id:
            return HttpResponse(status=200)

        order = Order.objects.filter(razorpay_order_id=razorpay_order_id).first()
        if not order:
            return HttpResponse(status=200)

        if int(payment_entity.get('amount', -1)) != _amount_in_paise(order.total):
            return HttpResponseBadRequest("Webhook amount mismatch.")
        if payment_entity.get('currency') != 'INR':
            return HttpResponseBadRequest("Webhook currency mismatch.")

        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order.pk)
            if event_name == 'payment.captured':
                if order.payment_status != 'PAID':
                    order.payment_status = 'PAID'
                    order.razorpay_payment_id = payment_id or order.razorpay_payment_id
                    order.save(update_fields=['payment_status', 'razorpay_payment_id'])
            elif event_name == 'payment.failed' and order.payment_status != 'PAID':
                order.payment_status = 'FAILED'
                order.razorpay_payment_id = payment_id or order.razorpay_payment_id
                order.save(update_fields=['payment_status', 'razorpay_payment_id'])
        return HttpResponse(status=200)
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        logger.exception("Invalid Razorpay webhook payload")
        return HttpResponseBadRequest("Invalid webhook payload.")


def register(request):
    if request.user.is_authenticated:
        return redirect('home')
    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            messages.success(request, 'Your account has been created.')
            return redirect('home')
    else:
        form = RegisterForm()
    return render(request, 'shop/register.html', {'form': form})


def rewards(request):
    return render(request, 'shop/rewards.html')
