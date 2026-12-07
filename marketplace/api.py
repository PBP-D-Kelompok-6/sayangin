# API Modul Marketplace & Transaksi untuk aplikasi Flutter, dibuat dengan Django REST Framework.
# Disambungkan di marketplace/urls.py dengan awalan "api/" -> /marketplace/api/...
# Filter katalog dan isi keranjang memakai fungsi yang sama dengan halaman web (views.py).
from collections.abc import Mapping

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import permissions, serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.response import Response

from main.permissions import IsPersonal  # keranjang & pesanan hanya untuk akun personal (lembaga tidak jual-beli)
from marketplace.models import CartItem, Order, Product
from marketplace.templatetags.rupiah import rupiah
from main.models import UserAddress
from marketplace.forms import SIZES, ProductForm
from marketplace.views import (ADDRESS_FIELDS, SELLER_NEXT_LABEL, _address_to_checkout_dict, _cart_groups,
                               _create_orders, _own_product, _save_product, _shipping_details, _status_counts,
                               _subtotal, _user_saved_addresses, apply_order_action, filter_products)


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
    is_mine = serializers.SerializerMethodField()

    class Meta(ProductSerializer.Meta):
        fields = ProductSerializer.Meta.fields + ['description', 'condition_note', 'used_duration',
                                                  'weight_grams', 'photos', 'in_cart', 'is_mine']

    def get_photos(self, product):
        return [_absolute(self.context['request'], p) for p in product.photos]

    def get_is_mine(self, product):
        return product.seller == self.context['request'].user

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
    is_seller = serializers.SerializerMethodField()
    next_action = serializers.SerializerMethodField()

    class Meta(OrderSerializer.Meta):
        fields = OrderSerializer.Meta.fields + ['recipient', 'phone', 'address', 'city', 'tracking_number',
                                                'eta', 'steps', 'is_seller', 'next_action']

    def get_steps(self, order):
        return order.steps()

    def get_is_seller(self, order):
        return order.seller == self.context['request'].user

    def get_next_action(self, order):
        """Tombol untuk yang sedang melihat: {action, label} atau null (sama dengan halaman web)."""
        user = self.context['request'].user
        if order.seller == user and order.status in SELLER_NEXT_LABEL:
            return {'action': 'advance', 'label': SELLER_NEXT_LABEL[order.status]}
        if order.buyer == user and order.status == 'tiba':
            return {'action': 'confirm', 'label': 'Pesanan diterima'}
        return None


# Barang milik penjual: ada status draf/terjual dan isian yang dibutuhkan form ubah barang
class MyProductSerializer(ProductSerializer):
    class Meta(ProductSerializer.Meta):
        fields = ProductSerializer.Meta.fields + ['condition_note', 'weight_grams', 'is_draft', 'is_sold']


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
        raw_id = request.data.get('product')
        if isinstance(raw_id, bool):
            return Response({'detail': 'ID barang tidak valid.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            product_id = int(raw_id)
        except (TypeError, ValueError):
            return Response({'detail': 'ID barang tidak valid.'}, status=status.HTTP_400_BAD_REQUEST)
        product = get_object_or_404(Product.objects.available(), pk=product_id)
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

def _clean_text(data, key):
    val = data.get(key)
    return '' if val is None else str(val).strip()


def _checkout_address(request, profile, addresses):
    """Alamat terpilih: address_id dari profil, atau alamat baru (baru disimpan saat checkout valid)."""
    data = request.data if request.method == 'POST' else request.GET
    addr_id = _clean_text(data, 'address_id')
    if addr_id:
        addr = next((a for a in addresses if str(a.pk) == addr_id), None)
        return (_address_to_checkout_dict(addr, request.user, profile), None) if addr else (None, None)
    if request.method == 'POST' and _clean_text(data, 'address'):
        fields = {f: _clean_text(data, f) for f in (*ADDRESS_FIELDS, 'postal_code')}
        if not all(fields[f] for f in ADDRESS_FIELDS):
            return None, None
        addr = UserAddress(
            user=request.user, recipient_name=fields['recipient'], phone_number=fields['phone'],
            address=fields['address'], city=fields['city'], postal_code=fields['postal_code'], is_primary=not addresses)
        return _address_to_checkout_dict(addr, request.user, profile), addr
    if city := _clean_text(data, 'city'):
        # alamat baru yang belum disimpan: cukup kota & kode pos supaya ongkir yang tampil = ongkir saat bayar
        return {'address_id': None, 'city': city, 'postal_code': _clean_text(data, 'postal_code')}, None
    primary = next((a for a in addresses if a.is_primary), addresses[0] if addresses else None)
    return (_address_to_checkout_dict(primary, request.user, profile), None) if primary else (None, None)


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
    address, new_addr = _checkout_address(request, profile, addresses)
    if request.method == 'POST':
        if not (address and all(address.get(f) for f in ADDRESS_FIELDS)):
            return Response({'detail': 'Lengkapi alamat pengiriman: nama, nomor HP, alamat, dan kota.'},
                            status=status.HTTP_400_BAD_REQUEST)
        couriers = {str(s.pk): request.data.get(f'courier_{s.pk}') for s, _ in groups}
        if any(c not in Order.COURIER_COST for c in couriers.values()):
            return Response({'detail': 'Pilih kurir untuk setiap penjual dulu.'}, status=status.HTTP_400_BAD_REQUEST)
        payment = request.data.get('payment')
        if payment not in dict(Order.PAYMENT_CHOICES):
            return Response({'detail': 'Pilih metode pembayaran.'}, status=status.HTTP_400_BAD_REQUEST)
        details, _ = _shipping_details(groups, address)
        costs = {str(s.pk): details.get(str(s.pk), {}).get('costs', Order.COURIER_COST) for s, _ in groups}
        cost = {k: costs[k][v] for k, v in couriers.items()}
        with transaction.atomic():
            if new_addr is not None:
                new_addr.save()
                address = _address_to_checkout_dict(new_addr, request.user, profile)
            orders = _create_orders(request.user, groups, address, couriers, cost, payment)
        return Response({'orders': [o.pk for o in orders]}, status=status.HTTP_201_CREATED)

    details, _ = _shipping_details(groups, address) if address else ({}, {})
    costs = {str(s.pk): details.get(str(s.pk), {}).get('costs', Order.COURIER_COST) for s, _ in groups}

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


# GET  /marketplace/api/pesanan/<id>/ -> hanya pembeli atau penjualnya; orang lain dapat 404
# POST /marketplace/api/pesanan/<id>/ {action: advance (penjual) | confirm (pembeli, "Pesanan diterima")}
@api_view(['GET', 'POST'])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([IsPersonal])
def order_api(request, pk):
    order = get_object_or_404(Order.objects.select_related('buyer', 'seller').prefetch_related('items'), pk=pk)
    if request.user not in (order.buyer, order.seller):
        return Response({'detail': 'Pesanan tidak ditemukan.'}, status=status.HTTP_404_NOT_FOUND)
    if request.method == 'POST' and not apply_order_action(order, request.user, request.data.get('action')):
        return Response({'detail': 'Status pesanan ini tidak bisa diubah olehmu sekarang.'},
                        status=status.HTTP_400_BAD_REQUEST)
    return Response(OrderDetailSerializer(order, context={'request': request}).data)


# GET /marketplace/api/penjualan/ -> pesanan yang masuk ke penjual (barangku yang dibeli orang)
@api_view(['GET'])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([IsPersonal])
def sales_api(request):
    orders = Order.objects.filter(seller=request.user).prefetch_related('items').select_related('buyer', 'seller')
    return Response(OrderSerializer(orders, many=True, context={'request': request}).data)


# ---------- Jualanku: barang milik penjual (sama dengan /marketplace/barang-saya/ di web) ----------

def _form_errors(form):
    return Response({field: list(errors) for field, errors in form.errors.items()}, status=status.HTTP_400_BAD_REQUEST)


# GET  /marketplace/api/jualanku/ -> barang tayang/draf/terjual, pesanan yang perlu diproses, pilihan form
# POST /marketplace/api/jualanku/ multipart (atau form/JSON): name, category, size, condition, condition_note,
#      price, weight_grams, city, photos (1-4 file), action ("draft" = simpan draf) -> barang baru
@api_view(['GET', 'POST'])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([IsPersonal])
def my_products_api(request):
    if request.method == 'POST':
        if not isinstance(request.data, Mapping):
            return Response({'detail': 'Format data tidak valid.'}, status=status.HTTP_400_BAD_REQUEST)
        form = ProductForm(request.data, request.FILES)
        if not form.is_valid():
            return _form_errors(form)
        product = _save_product(request, form)
        return Response(MyProductSerializer(product, context={'request': request}).data, status=status.HTTP_201_CREATED)
    items = Product.objects.filter(seller=request.user)
    context = {'request': request}
    own_orders = Order.objects.filter(seller=request.user)
    return Response({
        'available': MyProductSerializer(items.available(), many=True, context=context).data,
        'drafts': MyProductSerializer(items.filter(is_draft=True), many=True, context=context).data,
        'sold': MyProductSerializer(items.filter(is_sold=True), many=True, context=context).data,
        'to_handle': OrderSerializer(own_orders.filter(status__in=list(SELLER_NEXT_LABEL))
                                     .prefetch_related('items').select_related('buyer', 'seller'),
                                     many=True, context=context).data,
        'sale_counts': [{'label': label, 'count': n} for label, n in _status_counts(own_orders)],
        'categories': [{'value': v, 'label': l} for v, l in Product.CATEGORY_CHOICES],
        'conditions': [{'value': v, 'label': l} for v, l in Product.CONDITION_CHOICES],
        'sizes': SIZES,
    })


# POST   /marketplace/api/jualanku/<id>/ multipart/form/JSON (isian sama dengan tambah; tanpa foto = foto lama tetap)
# DELETE /marketplace/api/jualanku/<id>/
# Hanya pemilik dan hanya selama belum terjual (views._own_product), sama dengan web.
@api_view(['POST', 'DELETE'])
@authentication_classes([CsrfExemptSessionAuthentication])
@permission_classes([IsPersonal])
def my_product_api(request, pk):
    product = _own_product(request, pk)
    if request.method == 'DELETE':
        product.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
    if not isinstance(request.data, Mapping):
        return Response({'detail': 'Format data tidak valid.'}, status=status.HTTP_400_BAD_REQUEST)
    form = ProductForm(request.data, request.FILES, instance=product)
    if not form.is_valid():
        return _form_errors(form)
    product = _save_product(request, form)
    return Response(MyProductSerializer(product, context={'request': request}).data)
