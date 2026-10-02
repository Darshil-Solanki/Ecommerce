import json
from .models import Customer, Product, Order, OrderItem, ShippingAddress

def cookie_cart(request):
    try:
        cart = json.loads(request.COOKIES['cart'])
    except:
        cart = {}

    items = []
    order = {'get_cart_total':0, 'get_cart_items':0, 'shipping':False}
    cart_items = order['get_cart_items']

    for i in cart:
        try:
            if(cart[i]['quantity']>0):
                cart_items += cart[i]['quantity']

                product = Product.objects.get(pk=i)
                total = (product.price * cart[i]['quantity'])

                order['get_cart_total'] += total
                order['get_cart_items'] += cart[i]['quantity']

                item = {
                    'id': product.pk,
                    'product': {'id':product.pk, 'name':product.name, 'price':product.price,
                    'image_url' : product.image_url}, 'quantity':cart[i]['quantity'],
                    'digital':product.digital, 'get_total':total
                }
                items.append(item)

                if not product.digital:
                    order['shipping'] = True
        except:
            pass

    return {'cart_items':cart_items, 'order':order, 'items':items}


def cart_data(request):
    if request.user.is_authenticated:
        customer = request.user.customer
        order, _ = Order.objects.get_or_create(customer=customer, complete=False)
        items = order.orderitem_set.all()
        cart_items = order.get_cart_items

    else:
        cookie_data = cookie_cart(request)
        cart_items = cookie_data['cart_items']
        order = cookie_data['order']
        items = cookie_data['items']

    return {'cart_items':cart_items, 'order':order, 'items':items}

def guest_order(request, data):
    name = data['form']['name']
    email = data['form']['email']

    cookie_data = cookie_cart(request)
    items = cookie_data['items']
    customer, _ = Customer.objects.get_or_create(email=email)
    customer.name = name
    customer.save()

    order = Order.objects.create(customer=customer, complete=False)

    for item in items:
        product = Product.objects.get(id=item['id'])
        order_item = OrderItem.objects.create(product=product, order=order, 
                                              quantity=(item['quantity'] if item['quantity']>0 else -1*item['quantity']), # negative quantity = freebies
        )

    return customer, order
