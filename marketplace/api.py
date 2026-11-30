# API Modul Marketplace & Transaksi untuk aplikasi Flutter, dibuat dengan Django REST Framework.
# Disambungkan di marketplace/urls.py dengan awalan "api/" -> /marketplace/api/...
# Filter katalog dan isi keranjang memakai fungsi yang sama dengan halaman web (views.py).
from django.shortcuts import get_object_or_404
from rest_framework import permissions, serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.response import Response

from main.permissions import IsPersonal  # keranjang & pesanan hanya untuk akun personal (lembaga tidak jual-beli)
from marketplace.models import CartItem, Order, Product
from marketplace.templatetags.rupiah import rupiah
from main.models import UserAddress
from marketplace.views import (ADDRESS_FIELDS, _address_to_checkout_dict, _cart_groups, _create_orders,
                               _shipping_details, _subtotal, _user_saved_addresses, filter_products)


class CsrfExemptSessionAuthentication(SessionAuthentication):
    """Login Flutter memakai session cookie (pbp_django_auth). CSRF tidak dicek karena
    aplikasi HP tidak punya form HTML yang membawa token CSRF."""

    def enforce_csrf(self, request):
        return


def _absolute(request, path):
    # Image.network di Flutter butuh URL lengkap, bukan "/static/..."
    return request.build_absolute_uri(path)


class ProductSerializer(serializers.ModelSerializer):
    price_label = serializers.SerializerMethodField()
    category_label = serializers.CharField(source='get_category_display')
    condition_label = serializers.CharField(source='get_condition_display')
    seller = serializers.CharField(source='seller.username')
    photo = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = ['id', 'name', 'price', 'price_label', 'category', 'category_label', 'condition',
                  'condition_label', 'size', 'city', 'seller', 'photo']

    def get_price_label(self, product):
        return rupiah(product.price)

    def get_photo(self, product):
        return _absolute(self.context['request'], product.photo)


class ProductDetailSerializer(ProductSerializer):
    photos = serializers.SerializerMethodField()
    in_cart = serializers.SerializerMethodField()

    class Meta(ProductSerializer.Meta):
        fields = ProductSerializer.Meta.fields + ['description', 'condition_note', 'used_duration',
                                                  'weight_grams', 'photos', 'in_cart']

    def get_photos(self, product):
        return [_absolute(self.context['request'], p) for p in product.photos]

    def get_in_cart(self, product):
        user = self.context['request'].user
        return user.is_authenticated and CartItem.objects.filter(user=user, product=product).exists()


class OrderSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source='get_status_display')
    courier_label = serializers.CharField(source='get_courier_display')
    payment_label = serializers.CharField(source='get_payment_method_display')
    seller = serializers.CharField(source='seller.username')
    buyer = serializers.CharField(source='buyer.username')
    items = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = ['id', 'code', 'status', 'status_label', 'seller', 'buyer', 'courier_label', 'payment_label',
                  'subtotal', 'shipping_cost', 'total', 'created_at', 'items']

    def get_items(self, order):
        return [{'product_id': i.product_id, 'name': i.name, 'price': i.price,
                 'photo': _absolute(self.context['request'], i.photo)} for i in order.items.all()]


class OrderDetailSerializer(OrderSerializer):
    steps = serializers.SerializerMethodField()

    class Meta(OrderSerializer.Meta):
        fields = OrderSerializer.Meta.fields + ['recipient', 'phone', 'address', 'city', 'tracking_number',
                                                'eta', 'steps']

    def get_steps(self, order):
        return order.steps()


# ---------- Katalog (boleh tanpa login) ----------

# GET /marketplace/api/katalog/?q=&kategori=&kondisi=&ukuran=&lokasi=&penjual=&min=&maks=&urut=
@api_view(['GET'])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([permissions.AllowAny])
def catalog_api(request):
    products = filter_products(request.GET)
    return Response({
        'count': products.count(),
        'results': ProductSerializer(products, many=True, context={'request': request}).data,
        'categories': [{'value': v, 'label': l} for v, l in Product.CATEGORY_CHOICES],
        'conditions': [{'value': v, 'label': l} for v, l in Product.CONDITION_CHOICES],
    })


# GET /marketplace/api/katalog/<id>/ ; draf hanya terlihat oleh penjualnya (sama dengan web)
@api_view(['GET'])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([permissions.AllowAny])
def product_api(request, pk):
    product = get_object_or_404(Product.objects.select_related('seller').prefetch_related('extra_photos'), pk=pk)
    if product.is_draft and product.seller != request.user:
        return Response({'detail': 'Barang ini belum tayang.'}, status=status.HTTP_404_NOT_FOUND)
    return Response(ProductDetailSerializer(product, context={'request': request}).data)


# ---------- Keranjang (wajib login, akun personal) ----------

def _cart_response(request):
    groups = _cart_groups(request.user)
    context = {'request': request}
    return {
        'count': sum(len(items) for _, items in groups),
        'subtotal': _subtotal(groups),
        'subtotal_label': rupiah(_subtotal(groups)),
        'groups': [{'seller': seller.username,
                    'items': ProductSerializer([i.product for i in items], many=True, context=context).data}
                   for seller, items in groups],
    }


# GET  /marketplace/api/keranjang/            -> isi keranjang per penjual
# POST /marketplace/api/keranjang/ {product}  -> tambah barang
@api_view(['GET', 'POST'])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([IsPersonal])
def cart_api(request):
    if request.method == 'POST':
        product = get_object_or_404(Product.objects.available(), pk=request.data.get('product'))
        if product.seller == request.user:
            return Response({'detail': 'Ini barangmu sendiri.'}, status=status.HTTP_400_BAD_REQUEST)
        CartItem.objects.get_or_create(user=request.user, product=product)
        return Response(_cart_response(request), status=status.HTTP_201_CREATED)
    return Response(_cart_response(request))


# DELETE /marketplace/api/keranjang/<product_id>/
@api_view(['DELETE'])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([IsPersonal])
def cart_item_api(request, pk):
    CartItem.objects.filter(user=request.user, product_id=pk).delete()
    return Response(_cart_response(request))


# ---------- Checkout (wajib login, akun personal) ----------
# Web memakai 3 langkah dengan session; aplikasi cukup 1 layar: GET untuk pilihan, POST untuk membayar.
# Ongkir dan pembuatan pesanan memakai fungsi yang sama dengan web (views._shipping_details, _create_orders).

def _checkout_address(request, profile, addresses):
    """Alamat terpilih: address_id dari profil, atau alamat baru (disimpan ke profil seperti di web)."""
    data = request.data if request.method == 'POST' else request.GET
    addr_id = str(data.get('address_id', '')).strip()
    if addr_id:
        addr = next((a for a in addresses if str(a.pk) == addr_id), None)
        return _address_to_checkout_dict(addr, request.user, profile) if addr else None
    if request.method == 'POST' and data.get('address'):
        fields = {f: str(data.get(f, '')).strip() for f in (*ADDRESS_FIELDS, 'postal_code')}
        if not all(fields[f] for f in ADDRESS_FIELDS):
            return None
        addr = UserAddress.objects.create(
            user=request.user, recipient_name=fields['recipient'], phone_number=fields['phone'],
            address=fields['address'], city=fields['city'], postal_code=fields['postal_code'], is_primary=not addresses)
        return _address_to_checkout_dict(addr, request.user, profile)
    if data.get('city'):
        # alamat baru yang belum disimpan: cukup kota & kode pos supaya ongkir yang tampil = ongkir saat bayar
        return {'address_id': None, 'city': str(data['city']).strip(), 'postal_code': str(data.get('postal_code', '')).strip()}
    primary =next((a for a in addresses if a.is_primary), addresses[0] if addresses else None)
    return _address_to_checkout_dict(primary, request.user, profile) if primary else None


# GET  /marketplace/api/checkout/?address_id=  -> alamat, kurir+ongkir per penjual, metode bayar
# POST /marketplace/api/checkout/ {address_id | recipient,phone,address,city,postal_code,
#                                  courier_<id penjual>, payment} -> buat pesanan
@api_view(['GET', 'POST'])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([IsPersonal])
def checkout_api(request):
    groups = _cart_groups(request.user)
    if not groups:
        return Response({'detail': 'Keranjangmu kosong.'}, status=status.HTTP_400_BAD_REQUEST)
    profile, addresses = _user_saved_addresses(request.user)
    address = _checkout_address(request, profile, addresses)
    if request.method == 'POST' and not (address and all(address.get(f) for f in ADDRESS_FIELDS)):
        return Response({'detail': 'Lengkapi alamat pengiriman: nama, nomor HP, alamat, dan kota.'},
                        status=status.HTTP_400_BAD_REQUEST)
    details, _ = _shipping_details(groups, address) if address else ({}, {})
    costs = {str(s.pk): details.get(str(s.pk), {}).get('costs', Order.COURIER_COST) for s, _ in groups}

    if request.method == 'POST':
        couriers = {str(s.pk): request.data.get(f'courier_{s.pk}') for s, _ in groups}
        if any(c not in Order.COURIER_COST for c in couriers.values()):
            return Response({'detail': 'Pilih kurir untuk setiap penjual dulu.'}, status=status.HTTP_400_BAD_REQUEST)
        payment = request.data.get('payment')
        if payment not in dict(Order.PAYMENT_CHOICES):
            return Response({'detail': 'Pilih metode pembayaran.'}, status=status.HTTP_400_BAD_REQUEST)
        cost = {k: costs[k][v] for k, v in couriers.items()}
        orders = _create_orders(request.user, groups, address, couriers, cost, payment)
        return Response({'orders': [o.pk for o in orders]}, status=status.HTTP_201_CREATED)

    context = {'request': request}
    labels = dict(Order.COURIER_CHOICES)
    return Response({
        'address': address,
        'addresses': [_address_to_checkout_dict(a, request.user, profile) | {'is_primary': a.is_primary}
                      for a in addresses],
        'groups': [{
            'seller_id': s.pk,
            'seller': s.username,
            'items': ProductSerializer([i.product for i in items], many=True, context=context).data,
            'couriers': [{'value': k, 'label': details.get(str(s.pk), {}).get('labels', {}).get(k, labels[k]),
                          'cost': costs[str(s.pk)][k]} for k in labels],
        } for s, items in groups],
        'payments': [{'value': v, 'label': l} for v, l in Order.PAYMENT_CHOICES],
        'subtotal': _subtotal(groups),
    })


# ---------- Pesanan (wajib login, akun personal) ----------

# GET /marketplace/api/pesanan/ -> pesanan yang kubeli, terbaru dulu
@api_view(['GET'])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([IsPersonal])
def orders_api(request):
    orders = Order.objects.filter(buyer=request.user).prefetch_related('items').select_related('buyer', 'seller')
    return Response(OrderSerializer(orders, many=True, context={'request': request}).data)


# GET /marketplace/api/pesanan/<id>/ -> hanya pembeli atau penjualnya; orang lain dapat 404
@api_view(['GET'])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([IsPersonal])
def order_api(request, pk):
    order = get_object_or_404(Order.objects.select_related('buyer', 'seller').prefetch_related('items'), pk=pk)
    if request.user not in (order.buyer, order.seller):
        return Response({'detail': 'Pesanan tidak ditemukan.'}, status=status.HTTP_404_NOT_FOUND)
    return Response(OrderDetailSerializer(order, context={'request': request}).data)
