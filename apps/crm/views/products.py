from django.contrib import messages
from django.shortcuts import redirect

from ..forms import ProductForm
from ..models import Product, ProductCategory
from .base import Column, DeleteView, Filter, FormPage, ListView, Tab
from .leads import text_search, unit_filter

AREA = 'crm_crm_products'


class ProductList(ListView):
    area, required_permission = AREA, f'{AREA}.view'
    model, page, title, icon = Product, 'product_list', 'Products', 'package'
    subtitle, default_order, import_kind = 'What you sell, with prices and specifications.', 'name', 'products'
    add_url, add_label = 'crm:product_add', 'New product'
    search_hint, empty_text = 'Name, model or brand', 'Add products here or import a price list.'
    columns = (
        Column('name', 'Name', lambda item: item.name, 'title', 'name'),
        Column('sku', 'Model / SKU', lambda item: item.sku, sort='sku'),
        Column('unit', 'Unit', lambda item: item.unit.name, sort='unit__sort_order'),
        Column('category', 'Category', lambda item: item.category.name if item.category else '', sort='category__name'),
        Column('price', 'Price', lambda item: item.price_on(), 'price'),
        Column('state', 'Status', lambda item: 'Can be quoted' if item.is_active else 'Not sold any more', 'badge', 'is_active',
               tone=lambda item: 'success' if item.is_active else 'neutral'),
        Column('brand', 'Brand', lambda item: item.brand, sort='brand', hidden=True),
        Column('tax', 'VAT %', lambda item: item.tax_percent, 'number', 'tax_percent', hidden=True),
        Column('warranty', 'Warranty (months)', lambda item: item.warranty_months, 'number', 'warranty_months', hidden=True),
    )
    tabs = (Tab('active', 'Can be quoted', lambda rows, view: rows.filter(is_active=True)), Tab('all', 'All', lambda rows, view: rows))
    filters = (unit_filter(), Filter('category', 'Category', lambda view: view.categories(), lambda rows, value, view: rows.filter(category_id=value)))

    def categories(self):
        if not hasattr(self, '_categories'):
            self._categories = [(item.pk, f'{item.unit}: {item.name}') for item in
                                ProductCategory.objects.filter(tenant=self.tenant).select_related('unit')]
        return self._categories

    def queryset(self):
        return super().queryset().select_related('unit', 'category').prefetch_related('prices')

    def search(self, rows, text):
        return text_search(rows, text, ('name', 'sku', 'brand'))

    def row_url(self, item):
        return item.get_absolute_url() if self.may()['edit'] else ''


class ProductEdit(FormPage):
    area, model, form_class, noun, icon, list_url = AREA, Product, ProductForm, 'product', 'package', 'crm:product_list'

    def initial(self):
        return {'unit': self.units()[0].pk if self.units() else None, **super().initial()}

    def page(self, form, record, status=200, **extra):
        prices = record.prices.all()[:12] if record else []
        return super().page(form, record, status, prices=prices, categories=[name for _, name in self.category_names()],
                            cancel_url='/crm/products/', delete_url=f'/crm/products/{record.pk}/delete/' if record and self.may()['delete'] else '', **extra)

    def category_names(self):
        return ProductCategory.objects.filter(tenant=self.tenant).values_list('pk', 'name')

    def save(self, form, record):
        product = form.save()
        messages.success(self.request, f'{product.name} saved.')
        return redirect(self.list_url)


class ProductDelete(DeleteView):
    area, model, required_permission, list_url = AREA, Product, f'{AREA}.delete', 'crm:product_list'
