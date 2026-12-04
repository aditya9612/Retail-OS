"""Standard multi-industry retail category hierarchy templates."""

from typing import TypedDict


class SubcategoryTemplateItem(TypedDict):
    name: str
    description: str


class RootCategoryTemplateItem(TypedDict):
    name: str
    description: str
    subcategories: list[SubcategoryTemplateItem]


class IndustryCategoryTemplate(TypedDict):
    label: str
    description: str
    categories: list[RootCategoryTemplateItem]


DEFAULT_CATEGORY_TEMPLATES: dict[str, IndustryCategoryTemplate] = {
    "grocery": {
        "label": "Grocery & Kirana",
        "description": "Staples, cooking oils, spices, dairy, beverages, snacks, fresh produce, and cleaning supplies",
        "categories": [
            {
                "name": "Grocery & Gourmet",
                "description": "Everyday kirana essentials, staples, packaged foods, and household items",
                "subcategories": [
                    {
                        "name": "Staples & Grains",
                        "description": "Rice, wheat flour, pulses, lentils, sugar, and salt",
                    },
                    {
                        "name": "Cooking Oils & Ghee",
                        "description": "Refined oils, mustard oil, groundnut oil, and pure ghee",
                    },
                    {
                        "name": "Spices & Masalas",
                        "description": "Whole spices, turmeric, chilli powder, and blended masalas",
                    },
                    {
                        "name": "Dairy & Bakery",
                        "description": "Fresh milk, curd, paneer, butter, cheese, bread, and cakes",
                    },
                    {
                        "name": "Beverages & Drinks",
                        "description": "Tea, coffee, fruit juices, soft drinks, and health drinks",
                    },
                    {
                        "name": "Snacks & Packaged Food",
                        "description": "Biscuits, namkeen, chips, noodles, sauces, and ready mixes",
                    },
                    {
                        "name": "Fruits & Vegetables",
                        "description": "Fresh seasonal fruits, leafy greens, and daily vegetables",
                    },
                    {
                        "name": "Dry Fruits & Nuts",
                        "description": "Almonds, cashews, raisins, dates, pistachios, and walnuts",
                    },
                    {
                        "name": "Household Cleaning",
                        "description": "Laundry detergents, dishwash liquids, floor cleaners, and fresheners",
                    },
                ],
            },
        ],
    },
    "fashion": {
        "label": "Fashion & Apparel",
        "description": "Mens, womens, and kids clothing, footwear, watches, bags, and accessories",
        "categories": [
            {
                "name": "Fashion & Apparel",
                "description": "Clothing, footwear, luggage, watches, and lifestyle fashion accessories",
                "subcategories": [
                    {
                        "name": "Mens Clothing",
                        "description": "Formal shirts, t-shirts, jeans, trousers, and ethnic wear",
                    },
                    {
                        "name": "Womens Clothing",
                        "description": "Sarees, kurtis, tops, dresses, leggings, and ethnic sets",
                    },
                    {
                        "name": "Kids Clothing",
                        "description": "Boys wear, girls dresses, infant outfits, and school wear",
                    },
                    {
                        "name": "Footwear & Shoes",
                        "description": "Sports shoes, casual sneakers, sandals, heels, and slippers",
                    },
                    {
                        "name": "Watches & Eyewear",
                        "description": "Wrist watches, smartwatches, sunglasses, and optical frames",
                    },
                    {
                        "name": "Bags & Luggage",
                        "description": "Backpacks, handbags, suitcases, duffel bags, and wallets",
                    },
                    {
                        "name": "Jewellery & Fashion Accessories",
                        "description": "Imitation jewellery, gold-plated sets, belts, scarves, and caps",
                    },
                ],
            },
        ],
    },
    "electronics": {
        "label": "Mobiles & Electronics",
        "description": "Smartphones, laptops, audio gear, TVs, cameras, storage, and mobile accessories",
        "categories": [
            {
                "name": "Mobiles & Electronics",
                "description": "Consumer electronics, mobile devices, computers, and digital accessories",
                "subcategories": [
                    {
                        "name": "Smartphones & Tablets",
                        "description": "Android smartphones, feature phones, tablets, and e-readers",
                    },
                    {
                        "name": "Mobile Accessories",
                        "description": "Chargers, USB cables, power banks, cases, and screen guards",
                    },
                    {
                        "name": "Laptops & Computers",
                        "description": "Laptops, desktops, monitors, keyboards, and wireless mice",
                    },
                    {
                        "name": "Audio & Headphones",
                        "description": "Wireless earbuds, neckbands, headphones, and Bluetooth speakers",
                    },
                    {
                        "name": "Televisions & Home Entertainment",
                        "description": "Smart LED TVs, soundbars, home theatres, and streaming sticks",
                    },
                    {
                        "name": "Cameras & Smart Gadgets",
                        "description": "Digital cameras, webcams, tripods, and smart home sensors",
                    },
                    {
                        "name": "Computer Peripherals & Storage",
                        "description": "Pen drives, external hard drives, Wi-Fi routers, and printers",
                    },
                ],
            },
        ],
    },
    "home_kitchen": {
        "label": "Home, Kitchen & Appliances",
        "description": "Small and large appliances, cookware, home decor, bedding, furniture, and hardware",
        "categories": [
            {
                "name": "Home & Kitchen",
                "description": "Kitchen appliances, cookware, home furnishing, decor, and utility hardware",
                "subcategories": [
                    {
                        "name": "Kitchen Appliances",
                        "description": "Mixer grinders, induction cooktops, electric kettles, and toasters",
                    },
                    {
                        "name": "Large Appliances",
                        "description": "Refrigerators, washing machines, air conditioners, and microwaves",
                    },
                    {
                        "name": "Cookware & Dining",
                        "description": "Pressure cookers, frying pans, dinner sets, flasks, and lunch boxes",
                    },
                    {
                        "name": "Home Decor & Lighting",
                        "description": "LED bulbs, table lamps, wall clocks, curtains, and wall art",
                    },
                    {
                        "name": "Furnishing & Bedding",
                        "description": "Bedsheets, pillows, comforters, bath towels, and floor mats",
                    },
                    {
                        "name": "Storage & Home Organization",
                        "description": "Airtight containers, kitchen racks, baskets, and folding wardrobes",
                    },
                    {
                        "name": "Furniture & Fittings",
                        "description": "Office chairs, study tables, bookshelves, and modular racks",
                    },
                    {
                        "name": "Tools & Hardware",
                        "description": "Hand tool kits, power drills, padlocks, and electrical switches",
                    },
                ],
            },
        ],
    },
    "beauty_personal_care": {
        "label": "Beauty, Baby & Personal Care",
        "description": "Skincare, haircare, cosmetics, fragrances, daily hygiene, and baby care products",
        "categories": [
            {
                "name": "Beauty & Personal Care",
                "description": "Personal grooming, cosmetics, skincare, bath hygiene, and baby care",
                "subcategories": [
                    {
                        "name": "Skin Care",
                        "description": "Face washes, moisturizers, sunscreens, serums, and body lotions",
                    },
                    {
                        "name": "Hair Care",
                        "description": "Shampoos, conditioners, hair oils, serums, and hair styling products",
                    },
                    {
                        "name": "Makeup & Cosmetics",
                        "description": "Lipsticks, foundations, compacts, eyeliners, and nail care",
                    },
                    {
                        "name": "Fragrances & Deodorants",
                        "description": "Perfumes, eau de toilette, body mists, and roll-on deodorants",
                    },
                    {
                        "name": "Bath & Hygiene",
                        "description": "Bathing soaps, shower gels, toothpastes, razors, and grooming kits",
                    },
                    {
                        "name": "Baby Care & Diapers",
                        "description": "Baby diapers, wet wipes, baby creams, powders, and feeding bottles",
                    },
                ],
            },
        ],
    },
    "pharmacy": {
        "label": "Health & Pharmacy",
        "description": "OTC healthcare, vitamins, supplements, first aid, and diagnostic devices",
        "categories": [
            {
                "name": "Health & Pharmacy",
                "description": "Wellness essentials, supplements, OTC healthcare, and home medical devices",
                "subcategories": [
                    {
                        "name": "Medicines & OTC",
                        "description": "Pain relief balms, cold syrups, antacids, bandages, and first aid kits",
                    },
                    {
                        "name": "Vitamins & Supplements",
                        "description": "Multivitamins, whey protein, immunity boosters, and herbal tonics",
                    },
                    {
                        "name": "Medical Devices & Care",
                        "description": "Digital thermometers, BP monitors, glucometers, oximeters, and masks",
                    },
                ],
            },
        ],
    },
    "books_stationery": {
        "label": "Books & Stationery",
        "description": "Academic books, literature, office stationery, and school art supplies",
        "categories": [
            {
                "name": "Books & Stationery",
                "description": "Printed books, exam guides, notebooks, writing instruments, and office goods",
                "subcategories": [
                    {
                        "name": "Books & Study Guides",
                        "description": "Fiction, non-fiction, school textbooks, and competitive exam books",
                    },
                    {
                        "name": "Office & School Supplies",
                        "description": "Notebooks, gel pens, files, calculators, adhesives, and art kits",
                    },
                ],
            },
        ],
    },
    "sports_toys": {
        "label": "Sports, Toys & Pets",
        "description": "Fitness gear, sports equipment, kids toys, baby strollers, and pet nutrition",
        "categories": [
            {
                "name": "Sports & Fitness",
                "description": "Gym equipment, yoga gear, and indoor or outdoor sports accessories",
                "subcategories": [
                    {
                        "name": "Fitness Equipment",
                        "description": "Dumbbells, yoga mats, resistance bands, skipping ropes, and shakers",
                    },
                    {
                        "name": "Outdoor & Indoor Games",
                        "description": "Cricket bats, badminton rackets, footballs, chess, and board games",
                    },
                ],
            },
            {
                "name": "Toys & Baby Gear",
                "description": "Kids play toys, learning games, strollers, and baby outdoor gear",
                "subcategories": [
                    {
                        "name": "Educational Toys & Games",
                        "description": "Building blocks, jigsaw puzzles, soft toys, and remote control cars",
                    },
                    {
                        "name": "Strollers & Kids Gear",
                        "description": "Baby strollers, walkers, high chairs, and cartoon school bags",
                    },
                ],
            },
            {
                "name": "Pet Supplies",
                "description": "Pet food, grooming care, and everyday pet accessories",
                "subcategories": [
                    {
                        "name": "Pet Food & Care",
                        "description": "Dog food, cat food, pet shampoos, collars, leashes, and chew toys",
                    },
                ],
            },
        ],
    },
    "automotive": {
        "label": "Automotive & Accessories",
        "description": "Two-wheeler and car helmets, lubricants, cleaning kits, and accessories",
        "categories": [
            {
                "name": "Automotive & Accessories",
                "description": "Vehicle care products, safety helmets, lubricants, and utility fittings",
                "subcategories": [
                    {
                        "name": "Bike & Car Care",
                        "description": "Riding helmets, engine oils, car polish, wipers, and air fresheners",
                    },
                ],
            },
        ],
    },
}

DEFAULT_CATEGORY_TEMPLATE_ORDER: list[str] = list(DEFAULT_CATEGORY_TEMPLATES.keys())
