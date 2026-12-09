from django.core.management.base import BaseCommand
from shop.models import Product

PRODUCTS = [
    ('Mobile phone', 'Electronics', 'Mobile phone from the original shopping website.', '60000.00', 'images/mobile-phone.jpg'),
    ('TV', 'Electronics', 'Television from the original shopping website.', '10000.00', 'images/tv.jpg'),
    ('Washing Machine', 'Home Appliances', 'Washing machine from the original shopping website.', '22000.00', 'images/washing-machine.jpg'),
    ('School Bag', 'Accessories', 'School bag.', '1200.00', 'images/school-bag.jpg'),
    ('Shoes', 'Fashion', 'Shoes.', '1800.00', 'images/shoes.jpg'),
    ('Fridge', 'Home Appliances', 'Refrigerator.', '25000.00', 'images/fridge.jpg'),
]

class Command(BaseCommand):
    help = 'Add sample products based on the uploaded website.'
    def handle(self, *args, **options):
        for name, category, description, price, image in PRODUCTS:
            Product.objects.update_or_create(name=name, defaults={
                'category': category, 'description': description,
                'price': price, 'image': image, 'available': True,
            })
        self.stdout.write(self.style.SUCCESS('Sample products loaded.'))
