from django.shortcuts import render
from django.http import JsonResponse
import json
from datetime import datetime
from .models import Product, Order, OrderItem, ShippingAddress
from.utils import cart_data, guest_order

# Create your views here.
def store(request):
    data = cart_data(request)

    cart_items = data['cart_items']
    products = Product.objects.all()

    context = {'products':products, 'cart_items':cart_items}
    return render(request, 'store.html', context)

def cart(request):
    data = cart_data(request)

    cart_items = data['cart_items']
    order = data['order']
    items = data['items']
    context = {'items':items, 'order':order, 'cart_items':cart_items}
    return render(request, 'cart.html', context)

def checkout(request):
    data = cart_data(request)

    cart_items = data['cart_items']
    order = data['order']
    items = data['items']

    context = {'items':items, 'order':order, 'cart_items':cart_items}
    return render(request, 'checkout.html', context)

def update_item(request):
    data = json.loads(request.body)
    product_id = data['product_id']
    action = data['action']

    customer = request.user.customer
    product = Product.objects.get(id=product_id)
    order, _ = Order.objects.get_or_create(customer=customer, complete=False)
    order_item, _ = OrderItem.objects.get_or_create(order=order, product=product, )

    if action == 'add':
        order_item.quantity = (order_item.quantity + 1)
    elif action == 'remove':
        order_item.quantity = (order_item.quantity - 1)

    order_item.save()

    if order_item.quantity<=0:
        order_item.delete()

    return JsonResponse('Item Updated', safe=False)

def process_order(request):
    transaction_id = datetime.now().timestamp()
    data = json.loads(request.body)

    if request.user.is_authenticated:
        customer = request.user.customer
        order, _ = Order.objects.get_or_create(customer=customer, complete=False)
    else:
        customer, order = guest_order(request, data)

    total = float(data['form']['total'])
    order.transaction_id = str(transaction_id)

    if total == order.get_cart_total:
        order.complete = True
    order.save()

    if order.shipping:
        ShippingAddress.objects.create(
            customer=customer, order=order,
            address = data['shipping']['address'],
            city = data['shipping']['city'],
            state = data['shipping']['state'],
            zipcode = data['shipping']['zipcode'],
            )
    return JsonResponse('Payment submitted', safe=False)