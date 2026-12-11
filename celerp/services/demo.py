# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Demo data seeding for new companies.

Seeds vertical-aware demo items so new users see a working UI immediately.
All demo records carry source="demo". The first successful import of that entity
type removes the ones the user never edited or used.
"""

from __future__ import annotations

import uuid
from copy import deepcopy

from sqlalchemy.ext.asyncio import AsyncSession

from celerp.events.engine import emit_event
from celerp.services.payment_terms import DEFAULT_PAYMENT_TERMS
from celerp.services.pricing import price_lists_in
from celerp.services.terms import DEFAULT_TERMS_CONDITIONS as _DEFAULT_TERMS_CONDITIONS, normalize_terms_templates
from celerp.services.money import to_float


_DEMO_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")  # sentinel, not a real user

# The ledger source every demo record is written with, core's and modules' alike.
DEMO_SOURCE = "demo"

# Generic demo items (no vertical / blank vertical)
# Prices use price list names as keys (e.g. "Retail", "Wholesale", "Cost").
# These are emitted as item.pricing.set events during seeding.
_GENERIC_ITEMS: list[dict] = [
    {
        "sku": "DEMO-001",
        "name": "[DEMO] Sample Item",
        "category": "General",
        "quantity": 10,
        "sell_by": "piece",
        "prices": {"Retail": 19.99, "Wholesale": 14.99, "Cost": 9.99},
        "status": "available",
        "description": "This is a demo item. Your first CSV import removes it unless you have edited or used it.",
        "barcode": "2000010000013",
        "attributes": {},
    },
]

# Vertical-specific demo items keyed by preset name
_VERTICAL_ITEMS: dict[str, list[dict]] = {
    "agricultural": [
        {
            "sku": "DEMO-AGR-001",
            "name": "[DEMO] Jasmine Rice - 25kg bag",
            "category": "grain_cereal",
            "quantity": 50,
            "sell_by": "piece",
            "prices": {"Retail": 32.00, "Wholesale": 22.00, "Cost": 14.00},
            "status": "available",
            "description": "[DEMO] Jasmine rice 25kg bag. Remove before going live.",
            "barcode": "2010010012503",
            "attributes": {"variety": "Jasmine", "moisture_pct": "14"},
        },
        {
            "sku": "DEMO-AGR-002",
            "name": "[DEMO] Cherry Tomatoes - 1kg punnet",
            "category": "fresh_produce",
            "quantity": 100,
            "sell_by": "piece",
            "prices": {"Retail": 3.50, "Wholesale": 2.20, "Cost": 1.40},
            "status": "available",
            "description": "[DEMO] Fresh cherry tomatoes 1kg punnet. Remove before going live.",
            "barcode": "2010020010012",
            "attributes": {"grade": "Class I"},
        },
        {
            "sku": "DEMO-AGR-003",
            "name": "[DEMO] NPK Fertilizer 15-15-15 - 50kg bag",
            "category": "fertilizer_chemical",
            "quantity": 20,
            "sell_by": "piece",
            "prices": {"Retail": 28.00, "Wholesale": 20.00, "Cost": 12.50},
            "status": "available",
            "description": "[DEMO] Balanced NPK fertilizer 50kg. Remove before going live.",
            "barcode": "2010030050003",
            "attributes": {"npk_ratio": "15-15-15"},
        },
        {
            "sku": "DEMO-AGR-004",
            "name": "[DEMO] Sunflower Seeds - 20kg bag",
            "category": "seeds",
            "quantity": 30,
            "sell_by": "piece",
            "prices": {"Retail": 45.00, "Wholesale": 30.00, "Cost": 18.00},
            "status": "available",
            "description": "[DEMO] High-yield sunflower seeds 20kg. Remove before going live.",
            "barcode": "2010040020004",
            "attributes": {"variety": "High-Oleic", "germination_pct": "95"},
        },
        {
            "sku": "DEMO-AGR-005",
            "name": "[DEMO] Dairy Cattle Feed Pellets - 25kg",
            "category": "livestock_feed",
            "quantity": 40,
            "sell_by": "piece",
            "prices": {"Retail": 38.00, "Wholesale": 27.00, "Cost": 16.00},
            "status": "available",
            "description": "[DEMO] Dairy cattle feed pellets 25kg bag. Remove before going live.",
            "barcode": "2010050025005",
            "attributes": {"species_target": "Dairy", "weight_kg": "25"},
        },
    ],
    "artwork": [
        {
            "sku": "DEMO-ART-001",
            "name": "[DEMO] Oil on Canvas - Abstract Landscape",
            "category": "painting",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 4500.00, "Wholesale": 3000.00, "Cost": 800.00},
            "status": "available",
            "description": "[DEMO] Original oil painting on canvas. Remove before going live.",
            "barcode": "2020010001001",
            "attributes": {"medium": "Oil on Canvas", "dimensions_cm": "90 x 120", "year_created": "2024"},
        },
        {
            "sku": "DEMO-ART-002",
            "name": "[DEMO] Bronze Sculpture - Figure Study",
            "category": "sculpture",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 12000.00, "Wholesale": 8000.00, "Cost": 3500.00},
            "status": "available",
            "description": "[DEMO] Limited edition bronze sculpture. Remove before going live.",
            "barcode": "2020020001002",
            "attributes": {"edition": "3/12", "height_cm": "45"},
        },
        {
            "sku": "DEMO-ART-003",
            "name": "[DEMO] Signed Lithograph Print - Edition 5/50",
            "category": "print_edition",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 850.00, "Wholesale": 550.00, "Cost": 200.00},
            "status": "available",
            "description": "[DEMO] Signed limited edition lithograph. Remove before going live.",
            "barcode": "2020030001003",
            "attributes": {"technique": "Lithograph", "edition": "5/50"},
        },
        {
            "sku": "DEMO-ART-004",
            "name": "[DEMO] Fine Art Photography - Archival Print",
            "category": "art_photography",
            "quantity": 3,
            "sell_by": "piece",
            "prices": {"Retail": 1200.00, "Wholesale": 780.00, "Cost": 300.00},
            "status": "available",
            "description": "[DEMO] Archival pigment print, framed. Remove before going live.",
            "barcode": "2020040001004",
            "attributes": {"print_type": "Archival Pigment", "edition": "2/10", "dimensions_cm": "70 x 90"},
        },
        {
            "sku": "DEMO-ART-005",
            "name": "[DEMO] Charcoal Drawing - Portrait Study",
            "category": "drawing",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 600.00, "Wholesale": 400.00, "Cost": 120.00},
            "status": "available",
            "description": "[DEMO] Original charcoal drawing on paper. Remove before going live.",
            "barcode": "2020050001005",
            "attributes": {"medium": "Charcoal on Paper", "dimensions_cm": "40 x 50", "year_created": "2024"},
        },
        {
            "sku": "DEMO-ART-006",
            "name": "[DEMO] Ceramic Decorative Vase - Hand-Glazed",
            "category": "decorative_art",
            "quantity": 4,
            "sell_by": "piece",
            "prices": {"Retail": 340.00, "Wholesale": 210.00, "Cost": 90.00},
            "status": "available",
            "description": "[DEMO] Hand-glazed ceramic decorative vase. Remove before going live.",
            "barcode": "2020060001006",
            "attributes": {"height_cm": "32"},
        },
    ],
    "automotive": [
        {
            "sku": "DEMO-AUTO-001",
            "name": "[DEMO] Front Brake Pad Set - OEM Grade",
            "category": "brake_suspension",
            "quantity": 20,
            "sell_by": "piece",
            "prices": {"Retail": 65.00, "Wholesale": 42.00, "Cost": 22.00},
            "status": "available",
            "description": "[DEMO] Front brake pad set, fits most sedans. Remove before going live.",
            "barcode": "2030010000015",
            "attributes": {"position": "Front"},
        },
        {
            "sku": "DEMO-AUTO-002",
            "name": "[DEMO] Engine Oil Filter - Universal",
            "category": "engine_part",
            "quantity": 50,
            "sell_by": "piece",
            "prices": {"Retail": 12.00, "Wholesale": 7.50, "Cost": 3.80},
            "status": "available",
            "description": "[DEMO] Universal engine oil filter. Remove before going live.",
            "barcode": "2030020000026",
            "attributes": {"thread_size": "M20x1.5", "compatibility": "Universal", "micron": "25"},
        },
        {
            "sku": "DEMO-AUTO-003",
            "name": "[DEMO] 205/55R16 All-Season Tire",
            "category": "tire_wheel",
            "quantity": 8,
            "sell_by": "piece",
            "prices": {"Retail": 120.00, "Wholesale": 82.00, "Cost": 55.00},
            "status": "available",
            "description": "[DEMO] All-season tire 205/55R16. Remove before going live.",
            "barcode": "2030030000037",
            "attributes": {"size": "205/55R16", "load_index": "91"},
        },
        {
            "sku": "DEMO-AUTO-004",
            "name": "[DEMO] 5W-30 Synthetic Engine Oil - 5L",
            "category": "fluid_lubricant",
            "quantity": 30,
            "sell_by": "piece",
            "prices": {"Retail": 38.00, "Wholesale": 25.00, "Cost": 14.00},
            "status": "available",
            "description": "[DEMO] Full synthetic 5W-30 engine oil 5L. Remove before going live.",
            "barcode": "2030040000048",
            "attributes": {"viscosity": "5W-30", "type": "Full Synthetic", "volume_l": "5"},
        },
        {
            "sku": "DEMO-AUTO-005",
            "name": "[DEMO] Front Bumper Cover - Primed",
            "category": "body_part_auto",
            "quantity": 6,
            "sell_by": "piece",
            "prices": {"Retail": 185.00, "Wholesale": 120.00, "Cost": 65.00},
            "status": "available",
            "description": "[DEMO] Front bumper cover, primed and ready to paint. Remove before going live.",
            "barcode": "2030050000059",
            "attributes": {"position": "Front"},
        },
        {
            "sku": "DEMO-AUTO-006",
            "name": "[DEMO] 12V Alternator - 120A",
            "category": "electrical_auto",
            "quantity": 10,
            "sell_by": "piece",
            "prices": {"Retail": 165.00, "Wholesale": 110.00, "Cost": 62.00},
            "status": "available",
            "description": "[DEMO] 12V alternator, 120A output. Remove before going live.",
            "barcode": "2030060000060",
            "attributes": {"output_a": "120"},
        },
        {
            "sku": "DEMO-AUTO-007",
            "name": "[DEMO] All-Weather Floor Mat Set - 4pc",
            "category": "interior_part",
            "quantity": 25,
            "sell_by": "piece",
            "prices": {"Retail": 55.00, "Wholesale": 35.00, "Cost": 18.00},
            "status": "available",
            "description": "[DEMO] All-weather rubber floor mat set, 4 pieces. Remove before going live.",
            "barcode": "2030070000071",
            "attributes": {"pieces": "4", "color": "Black"},
        },
    ],
    "blank": [
        {
            "sku": "DEMO-BLK-001",
            "name": "[DEMO] Custom Service Item A",
            "category": "General",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 100.00, "Wholesale": 75.00, "Cost": 50.00},
            "status": "available",
            "description": "[DEMO] Generic service placeholder. Remove before going live.",
            "barcode": "2040010000010",
            "attributes": {"unit": "hour", "type": "Service"},
        },
        {
            "sku": "DEMO-BLK-002",
            "name": "[DEMO] Custom Product Item B",
            "category": "General",
            "quantity": 10,
            "sell_by": "piece",
            "prices": {"Retail": 50.00, "Wholesale": 35.00, "Cost": 20.00},
            "status": "available",
            "description": "[DEMO] Generic product placeholder. Remove before going live.",
            "barcode": "2040020000027",
            "attributes": {"unit": "piece", "type": "Product"},
        },
        {
            "sku": "DEMO-BLK-003",
            "name": "[DEMO] Custom Bundle Item C",
            "category": "General",
            "quantity": 5,
            "sell_by": "piece",
            "prices": {"Retail": 200.00, "Wholesale": 140.00, "Cost": 80.00},
            "status": "available",
            "description": "[DEMO] Generic bundle placeholder. Remove before going live.",
            "barcode": "2040030000034",
            "attributes": {"unit": "bundle", "type": "Bundle"},
        },
    ],
    "books_media": [
        {
            "sku": "DEMO-BKS-001",
            "name": "[DEMO] Business Management Textbook",
            "category": "book",
            "quantity": 25,
            "sell_by": "piece",
            "prices": {"Retail": 49.99, "Wholesale": 32.00, "Cost": 18.00},
            "status": "available",
            "description": "[DEMO] Business management textbook, hardcover. Remove before going live.",
            "barcode": "2050010000016",
            "attributes": {"format": "Hardcover", "pages": "480", "language": "English"},
        },
        {
            "sku": "DEMO-BKS-002",
            "name": "[DEMO] Classic Rock Vinyl LP",
            "category": "music_vinyl",
            "quantity": 10,
            "sell_by": "piece",
            "prices": {"Retail": 29.99, "Wholesale": 18.00, "Cost": 9.00},
            "status": "available",
            "description": "[DEMO] 180g vinyl LP record. Remove before going live.",
            "barcode": "2050020000023",
            "attributes": {"format": "12-inch LP", "pressing": "180g", "genre": "Classic Rock"},
        },
        {
            "sku": "DEMO-BKS-003",
            "name": "[DEMO] Action RPG Video Game - Standard Edition",
            "category": "video_game",
            "quantity": 15,
            "sell_by": "piece",
            "prices": {"Retail": 59.99, "Wholesale": 40.00, "Cost": 25.00},
            "status": "available",
            "description": "[DEMO] Action RPG game, standard edition. Remove before going live.",
            "barcode": "2050030000030",
            "attributes": {"platform": "PlayStation 5", "rating": "PEGI 18", "region": "PAL"},
        },
        {
            "sku": "DEMO-BKS-004",
            "name": "[DEMO] Sports Trading Card Pack - 12 cards",
            "category": "trading_card",
            "quantity": 100,
            "sell_by": "piece",
            "prices": {"Retail": 8.99, "Wholesale": 5.50, "Cost": 2.80},
            "status": "available",
            "description": "[DEMO] Sports trading card pack, 12 cards. Remove before going live.",
            "barcode": "2050040000047",
            "attributes": {"cards_per_pack": "12", "series": "2024"},
        },
        {
            "sku": "DEMO-BKS-005",
            "name": "[DEMO] CD Album - Studio Release",
            "category": "music_cd",
            "quantity": 30,
            "sell_by": "piece",
            "prices": {"Retail": 18.00, "Wholesale": 12.00, "Cost": 6.00},
            "status": "available",
            "description": "[DEMO] CD album, studio release. Remove before going live.",
            "barcode": "2050050000054",
            "attributes": {"format": "CD", "genre": "Pop", "year": "2023"},
        },
        {
            "sku": "DEMO-BKS-006",
            "name": "[DEMO] 4K UHD Blu-ray - Feature Film",
            "category": "film_video",
            "quantity": 25,
            "sell_by": "piece",
            "prices": {"Retail": 29.00, "Wholesale": 19.00, "Cost": 9.00},
            "status": "available",
            "description": "[DEMO] 4K UHD Blu-ray feature film. Remove before going live.",
            "barcode": "2050060000061",
            "attributes": {"format": "4K UHD Blu-ray", "rating": "PG-13", "runtime_min": "142"},
        },
        {
            "sku": "DEMO-BKS-007",
            "name": "[DEMO] Graphic Novel - Collected Edition",
            "category": "comic",
            "quantity": 20,
            "sell_by": "piece",
            "prices": {"Retail": 24.00, "Wholesale": 16.00, "Cost": 8.00},
            "status": "available",
            "description": "[DEMO] Graphic novel collected edition. Remove before going live.",
            "barcode": "2050070000078",
            "attributes": {"publisher": "Independent"},
        },
    ],
    "coins_precious_metals": [
        {
            "sku": "DEMO-CPM-001",
            "name": "[DEMO] 1oz Gold Bullion Bar - 999.9 Fine",
            "category": "gold_bullion",
            "quantity": 5,
            "sell_by": "piece",
            "prices": {"Retail": 2050.00, "Wholesale": 1980.00, "Cost": 1920.00},
            "status": "available",
            "description": "[DEMO] 1 troy oz gold bar, 999.9 fine. Remove before going live.",
            "barcode": "2060010000015",
            "attributes": {"purity": "999.9", "weight_oz": "1", "mint_refinery": "PAMP Suisse"},
        },
        {
            "sku": "DEMO-CPM-002",
            "name": "[DEMO] 10oz Silver Bullion Bar - 999 Fine",
            "category": "silver_bullion",
            "quantity": 20,
            "sell_by": "piece",
            "prices": {"Retail": 290.00, "Wholesale": 270.00, "Cost": 255.00},
            "status": "available",
            "description": "[DEMO] 10 troy oz silver bar, 999 fine. Remove before going live.",
            "barcode": "2060020000022",
            "attributes": {"purity": "999", "weight_oz": "10", "mint_refinery": "Sunshine Mint"},
        },
        {
            "sku": "DEMO-CPM-003",
            "name": "[DEMO] American Eagle Gold Coin - 1oz 2024",
            "category": "bullion_coin",
            "quantity": 3,
            "sell_by": "piece",
            "prices": {"Retail": 2150.00, "Wholesale": 2050.00, "Cost": 1980.00},
            "status": "available",
            "description": "[DEMO] 2024 American Eagle 1oz gold bullion coin. Remove before going live.",
            "barcode": "2060030000039",
            "attributes": {"purity": "916.7", "year": "2024", "country": "USA"},
        },
        {
            "sku": "DEMO-CPM-004",
            "name": "[DEMO] Morgan Silver Dollar 1881-S MS65",
            "category": "numismatic_coin",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 850.00, "Wholesale": 650.00, "Cost": 480.00},
            "status": "available",
            "description": "[DEMO] 1881-S Morgan Silver Dollar graded MS65. Remove before going live.",
            "barcode": "2060040000046",
            "attributes": {"year": "1881", "mint_mark": "S", "grade": "MS65"},
        },
        {
            "sku": "DEMO-CPM-005",
            "name": "[DEMO] Platinum Bar - 1oz .9995",
            "category": "platinum_bullion",
            "quantity": 5,
            "sell_by": "piece",
            "prices": {"Retail": 1150.00, "Wholesale": 1080.00, "Cost": 1020.00},
            "status": "available",
            "description": "[DEMO] 1 troy oz platinum bar, .9995 fine. Remove before going live.",
            "barcode": "2060050000053",
            "attributes": {"metal": "Platinum", "weight_oz": "1", "purity": ".9995"},
        },
        {
            "sku": "DEMO-CPM-006",
            "name": "[DEMO] Graded Banknote - Uncirculated",
            "category": "banknote",
            "quantity": 3,
            "sell_by": "piece",
            "prices": {"Retail": 220.00, "Wholesale": 150.00, "Cost": 90.00},
            "status": "available",
            "description": "[DEMO] Graded uncirculated banknote. Remove before going live.",
            "barcode": "2060060000060",
            "attributes": {"country": "USA", "grade": "PMG 65", "year": "1934"},
        },
        {
            "sku": "DEMO-CPM-007",
            "name": "[DEMO] Commemorative Medal - Bronze",
            "category": "medal_token",
            "quantity": 12,
            "sell_by": "piece",
            "prices": {"Retail": 45.00, "Wholesale": 30.00, "Cost": 15.00},
            "status": "available",
            "description": "[DEMO] Bronze commemorative medal. Remove before going live.",
            "barcode": "2060070000077",
            "attributes": {"theme": "Anniversary", "diameter_mm": "38"},
        },
    ],
    "consulting": [
        {
            "sku": "DEMO-CON-001",
            "name": "[DEMO] Strategy Consulting - Day Rate",
            "category": "consulting_service",
            "inventory_type": "service",
            "quantity": 10,
            "sell_by": "piece",
            "prices": {"Retail": 2500.00, "Wholesale": 2000.00, "Cost": 1200.00},
            "status": "available",
            "description": "[DEMO] Senior consultant day rate. Remove before going live.",
            "barcode": "2070010000014",
            "attributes": {"rate_unit": "Per Day", "seniority": "Senior", "discipline": "Strategy"},
        },
        {
            "sku": "DEMO-CON-002",
            "name": "[DEMO] IT Consulting - Hourly Rate",
            "category": "consulting_service",
            "inventory_type": "service",
            "quantity": 40,
            "sell_by": "piece",
            "prices": {"Retail": 180.00, "Wholesale": 140.00, "Cost": 80.00},
            "status": "available",
            "description": "[DEMO] IT consultant hourly rate. Remove before going live.",
            "barcode": "2070020000021",
            "attributes": {"rate_unit": "Per Hour", "seniority": "Mid-level", "discipline": "IT"},
        },
        {
            "sku": "DEMO-CON-003",
            "name": "[DEMO] Project Management - Fixed Fee Package",
            "category": "consulting_service",
            "inventory_type": "service",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 15000.00, "Wholesale": 12000.00, "Cost": 7000.00},
            "status": "available",
            "description": "[DEMO] Fixed-fee project management engagement. Remove before going live.",
            "barcode": "2070030000038",
            "attributes": {"rate_unit": "Per Project", "duration_weeks": "12", "discipline": "PMO"},
        },
    ],
    "cosmetics": [
        {
            "sku": "DEMO-COS-001",
            "name": "[DEMO] Vitamin C Serum - 30ml",
            "category": "skincare",
            "quantity": 40,
            "sell_by": "piece",
            "prices": {"Retail": 45.00, "Wholesale": 28.00, "Cost": 12.00},
            "status": "available",
            "description": "[DEMO] Brightening Vitamin C face serum 30ml. Remove before going live.",
            "barcode": "2080010000013",
            "attributes": {"volume_ml": "30", "key_ingredient": "Vitamin C 15%", "skin_type": "All"},
        },
        {
            "sku": "DEMO-COS-002",
            "name": "[DEMO] Matte Liquid Lipstick - Shade 07",
            "category": "makeup",
            "quantity": 60,
            "sell_by": "piece",
            "prices": {"Retail": 22.00, "Wholesale": 13.00, "Cost": 5.50},
            "status": "available",
            "description": "[DEMO] Long-wear matte liquid lipstick, shade 07 Rose. Remove before going live.",
            "barcode": "2080020000020",
            "attributes": {"shade": "07 Rose", "finish": "Matte"},
        },
        {
            "sku": "DEMO-COS-003",
            "name": "[DEMO] Argan Oil Hair Mask - 250ml",
            "category": "haircare",
            "quantity": 30,
            "sell_by": "piece",
            "prices": {"Retail": 28.00, "Wholesale": 17.00, "Cost": 7.50},
            "status": "available",
            "description": "[DEMO] Deep conditioning argan oil hair mask 250ml. Remove before going live.",
            "barcode": "2080030000037",
            "attributes": {"volume_ml": "250", "hair_type": "Dry/Damaged", "key_ingredient": "Argan Oil"},
        },
        {
            "sku": "DEMO-COS-004",
            "name": "[DEMO] Floral Eau de Parfum - 50ml",
            "category": "fragrance",
            "quantity": 20,
            "sell_by": "piece",
            "prices": {"Retail": 95.00, "Wholesale": 58.00, "Cost": 25.00},
            "status": "available",
            "description": "[DEMO] Floral EDP fragrance 50ml. Remove before going live.",
            "barcode": "2080040000044",
            "attributes": {"volume_ml": "50", "concentration": "EDP", "notes": "Rose, Jasmine, Musk"},
        },
        {
            "sku": "DEMO-COS-005",
            "name": "[DEMO] Gel Nail Polish - 15ml",
            "category": "nail",
            "quantity": 60,
            "sell_by": "piece",
            "prices": {"Retail": 14.00, "Wholesale": 9.00, "Cost": 4.00},
            "status": "available",
            "description": "[DEMO] Gel nail polish 15ml. Remove before going live.",
            "barcode": "2080050000051",
            "attributes": {"finish": "Gloss", "color": "Rose"},
        },
        {
            "sku": "DEMO-COS-006",
            "name": "[DEMO] Body Wash - 500ml",
            "category": "personal_care",
            "quantity": 80,
            "sell_by": "piece",
            "prices": {"Retail": 9.00, "Wholesale": 5.50, "Cost": 2.50},
            "status": "available",
            "description": "[DEMO] Lavender body wash 500ml. Remove before going live.",
            "barcode": "2080060000068",
            "attributes": {"type": "Body Wash", "volume_ml": "500", "scent": "Lavender"},
        },
        {
            "sku": "DEMO-COS-007",
            "name": "[DEMO] Makeup Brush Set - 12pc",
            "category": "beauty_tool",
            "quantity": 35,
            "sell_by": "piece",
            "prices": {"Retail": 39.00, "Wholesale": 24.00, "Cost": 11.00},
            "status": "available",
            "description": "[DEMO] 12-piece makeup brush set. Remove before going live.",
            "barcode": "2080070000075",
            "attributes": {"pieces": "12", "use": "Face & Eye"},
        },
    ],
    "electronics": [
        {
            "sku": "DEMO-ELEC-001",
            "name": "[DEMO] 15.6-inch Laptop - Core i7 / 16GB / 512GB SSD",
            "category": "laptop",
            "quantity": 5,
            "sell_by": "piece",
            "prices": {"Retail": 1199.00, "Wholesale": 920.00, "Cost": 680.00},
            "status": "available",
            "description": "[DEMO] 15.6-inch laptop, i7 16GB 512GB SSD. Remove before going live.",
            "barcode": "2090010000018",
            "attributes": {"cpu": "Intel Core i7", "ram_gb": "16", "storage_gb": "512"},
        },
        {
            "sku": "DEMO-ELEC-002",
            "name": "[DEMO] Smartphone - 256GB Midnight Black",
            "category": "mobile_phone",
            "quantity": 10,
            "sell_by": "piece",
            "prices": {"Retail": 899.00, "Wholesale": 680.00, "Cost": 480.00},
            "status": "available",
            "description": "[DEMO] 6.7-inch smartphone 256GB, midnight black. Remove before going live.",
            "barcode": "2090020000025",
            "attributes": {"storage_gb": "256", "color": "Midnight Black", "network": "5G"},
        },
        {
            "sku": "DEMO-ELEC-003",
            "name": "[DEMO] True Wireless Earbuds with ANC",
            "category": "audio_equipment",
            "quantity": 15,
            "sell_by": "piece",
            "prices": {"Retail": 149.00, "Wholesale": 95.00, "Cost": 52.00},
            "status": "available",
            "description": "[DEMO] True wireless earbuds with active noise cancellation. Remove before going live.",
            "barcode": "2090030000032",
            "attributes": {"battery_hrs": "8+24", "anc": "Yes", "connectivity": "Bluetooth 5.3"},
        },
        {
            "sku": "DEMO-ELEC-004",
            "name": "[DEMO] 55-inch 4K OLED TV",
            "category": "tv_display",
            "quantity": 3,
            "sell_by": "piece",
            "prices": {"Retail": 1499.00, "Wholesale": 1100.00, "Cost": 750.00},
            "status": "available",
            "description": "[DEMO] 55-inch 4K OLED smart TV. Remove before going live.",
            "barcode": "2090040000049",
            "attributes": {"screen_size": "55-inch", "resolution": "4K OLED", "smart": "Yes"},
        },
        {
            "sku": "DEMO-ELEC-005",
            "name": "[DEMO] Gaming Console - Standard Edition",
            "category": "gaming_console",
            "quantity": 4,
            "sell_by": "piece",
            "prices": {"Retail": 499.00, "Wholesale": 390.00, "Cost": 280.00},
            "status": "available",
            "description": "[DEMO] Next-gen gaming console standard edition. Remove before going live.",
            "barcode": "2090050000056",
            "attributes": {"storage_gb": "825", "generation": "Current", "optical_drive": "Yes"},
        },
        {
            "sku": "DEMO-ELEC-006",
            "name": "[DEMO] 10-inch Tablet - 128GB WiFi",
            "category": "tablet",
            "quantity": 15,
            "sell_by": "piece",
            "prices": {"Retail": 329.00, "Wholesale": 250.00, "Cost": 180.00},
            "status": "available",
            "description": "[DEMO] 10-inch tablet 128GB WiFi. Remove before going live.",
            "barcode": "2090060000063",
            "attributes": {"storage_gb": "128", "connectivity": "WiFi"},
        },
        {
            "sku": "DEMO-ELEC-007",
            "name": "[DEMO] Mirrorless Camera Body - 24MP",
            "category": "camera",
            "quantity": 8,
            "sell_by": "piece",
            "prices": {"Retail": 899.00, "Wholesale": 720.00, "Cost": 560.00},
            "status": "available",
            "description": "[DEMO] Mirrorless camera body 24MP. Remove before going live.",
            "barcode": "2090070000070",
            "attributes": {"sensor": "APS-C", "megapixels": "24", "condition": "New"},
        },
        {
            "sku": "DEMO-ELEC-008",
            "name": "[DEMO] DDR5 RAM Module - 16GB",
            "category": "component_part",
            "quantity": 40,
            "sell_by": "piece",
            "prices": {"Retail": 65.00, "Wholesale": 48.00, "Cost": 32.00},
            "status": "available",
            "description": "[DEMO] DDR5 RAM module 16GB. Remove before going live.",
            "barcode": "2090080000087",
            "attributes": {"type": "DDR5", "capacity": "16GB", "speed_mhz": "5600"},
        },
    ],
    "fashion": [
        {
            "sku": "DEMO-FSH-001",
            "name": "[DEMO] Classic White Oxford Shirt - Size M",
            "category": "tops",
            "quantity": 30,
            "sell_by": "piece",
            "prices": {"Retail": 79.00, "Wholesale": 48.00, "Cost": 22.00},
            "status": "available",
            "description": "[DEMO] Classic white cotton oxford shirt size M. Remove before going live.",
            "barcode": "2100010000015",
            "attributes": {"size": "M", "material": "100% Cotton"},
        },
        {
            "sku": "DEMO-FSH-002",
            "name": "[DEMO] Slim-Fit Chino Trousers - Navy 32/32",
            "category": "bottoms",
            "quantity": 20,
            "sell_by": "piece",
            "prices": {"Retail": 89.00, "Wholesale": 55.00, "Cost": 25.00},
            "status": "available",
            "description": "[DEMO] Navy slim-fit chinos 32/32. Remove before going live.",
            "barcode": "2100020000022",
            "attributes": {"size": "32/32", "color": "Navy", "material": "98% Cotton 2% Elastane"},
        },
        {
            "sku": "DEMO-FSH-003",
            "name": "[DEMO] Leather Sneakers - White Size 42",
            "category": "footwear",
            "quantity": 12,
            "sell_by": "piece",
            "prices": {"Retail": 145.00, "Wholesale": 90.00, "Cost": 48.00},
            "status": "available",
            "description": "[DEMO] White leather low-top sneakers size 42. Remove before going live.",
            "barcode": "2100030000039",
            "attributes": {"size_eu": "42", "color": "White", "material": "Full Grain Leather"},
        },
        {
            "sku": "DEMO-FSH-004",
            "name": "[DEMO] Structured Tote Bag - Tan",
            "category": "bag_handbag",
            "quantity": 8,
            "sell_by": "piece",
            "prices": {"Retail": 220.00, "Wholesale": 135.00, "Cost": 65.00},
            "status": "available",
            "description": "[DEMO] Structured tan leather tote bag. Remove before going live.",
            "barcode": "2100040000046",
            "attributes": {"color": "Tan", "material": "Vegan Leather"},
        },
        {
            "sku": "DEMO-FSH-005",
            "name": "[DEMO] Wrap Dress - Midi",
            "category": "dress_jumpsuit",
            "quantity": 30,
            "sell_by": "piece",
            "prices": {"Retail": 68.00, "Wholesale": 42.00, "Cost": 18.00},
            "status": "available",
            "description": "[DEMO] Midi wrap dress. Remove before going live.",
            "barcode": "2100050000053",
            "attributes": {"size": "M", "color": "Navy", "fabric": "Viscose"},
        },
        {
            "sku": "DEMO-FSH-006",
            "name": "[DEMO] Wool Coat - Tailored",
            "category": "outerwear",
            "quantity": 18,
            "sell_by": "piece",
            "prices": {"Retail": 189.00, "Wholesale": 120.00, "Cost": 55.00},
            "status": "available",
            "description": "[DEMO] Tailored wool coat. Remove before going live.",
            "barcode": "2100060000060",
            "attributes": {"size": "L", "color": "Camel", "fabric": "Wool Blend"},
        },
        {
            "sku": "DEMO-FSH-007",
            "name": "[DEMO] Leather Belt - Full Grain",
            "category": "accessory_fashion",
            "quantity": 50,
            "sell_by": "piece",
            "prices": {"Retail": 45.00, "Wholesale": 28.00, "Cost": 12.00},
            "status": "available",
            "description": "[DEMO] Full grain leather belt. Remove before going live.",
            "barcode": "2100070000077",
            "attributes": {"color": "Brown", "material": "Full Grain Leather"},
        },
        {
            "sku": "DEMO-FSH-008",
            "name": "[DEMO] Performance Leggings - High Waist",
            "category": "activewear",
            "quantity": 60,
            "sell_by": "piece",
            "prices": {"Retail": 48.00, "Wholesale": 30.00, "Cost": 13.00},
            "status": "available",
            "description": "[DEMO] High waist performance leggings. Remove before going live.",
            "barcode": "2100080000084",
            "attributes": {"size": "S", "color": "Black", "fabric": "Nylon/Spandex"},
        },
        {
            "sku": "DEMO-FSH-009",
            "name": "[DEMO] One-Piece Swimsuit",
            "category": "swimwear",
            "quantity": 40,
            "sell_by": "piece",
            "prices": {"Retail": 52.00, "Wholesale": 33.00, "Cost": 15.00},
            "status": "available",
            "description": "[DEMO] One-piece swimsuit. Remove before going live.",
            "barcode": "2100090000091",
            "attributes": {"size": "M", "color": "Coral", "fabric": "Recycled Polyester"},
        },
    ],
    "food_beverage": [
        {
            "sku": "DEMO-F&B-001",
            "name": "[DEMO] Cold Brew Coffee - 330ml Can",
            "category": "beverage_nonalc",
            "quantity": 144,
            "sell_by": "piece",
            "prices": {"Retail": 3.50, "Wholesale": 2.10, "Cost": 1.10},
            "status": "available",
            "description": "[DEMO] Cold brew coffee 330ml can. Remove before going live.",
            "barcode": "2110010000019",
            "attributes": {"volume_ml": "330", "caffeine_mg": "150", "sugar": "0g"},
        },
        {
            "sku": "DEMO-F&B-002",
            "name": "[DEMO] Dark Chocolate Bar 72% - 100g",
            "category": "confectionery",
            "quantity": 200,
            "sell_by": "piece",
            "prices": {"Retail": 4.99, "Wholesale": 3.10, "Cost": 1.60},
            "status": "available",
            "description": "[DEMO] Dark chocolate 72% cacao 100g bar. Remove before going live.",
            "barcode": "2110020000026",
            "weight": 100, "weight_unit": "gram",
            "attributes": {"cacao_pct": "72"},
        },
        {
            "sku": "DEMO-F&B-003",
            "name": "[DEMO] Organic Pasta - Penne 500g",
            "category": "packaged_food",
            "quantity": 80,
            "sell_by": "piece",
            "prices": {"Retail": 2.99, "Wholesale": 1.80, "Cost": 0.90},
            "status": "available",
            "description": "[DEMO] Organic durum wheat penne 500g. Remove before going live.",
            "barcode": "2110030000033",
            "weight": 500, "weight_unit": "gram",
            "attributes": {"organic": "Yes"},
        },
        {
            "sku": "DEMO-F&B-004",
            "name": "[DEMO] Frozen Margherita Pizza - 400g",
            "category": "frozen_food",
            "quantity": 50,
            "sell_by": "piece",
            "prices": {"Retail": 6.99, "Wholesale": 4.20, "Cost": 2.20},
            "status": "available",
            "description": "[DEMO] Frozen margherita pizza 400g. Remove before going live.",
            "barcode": "2110040000040",
            "weight": 400, "weight_unit": "gram",
            "attributes": {"diameter_cm": "30", "vegetarian": "Yes"},
        },
        {
            "sku": "DEMO-F&B-005",
            "name": "[DEMO] Deli Garden Salad - 300g",
            "category": "fresh_food",
            "quantity": 40,
            "sell_by": "piece",
            "prices": {"Retail": 6.50, "Wholesale": 4.00, "Cost": 2.20},
            "status": "available",
            "description": "[DEMO] Deli garden salad 300g. Remove before going live.",
            "barcode": "2110050000057",
            "weight": 300, "weight_unit": "gram",
            "attributes": {"storage_condition": "Refrigerated", "expiry_date": "2026-07-01"},
        },
        {
            "sku": "DEMO-F&B-006",
            "name": "[DEMO] All-Purpose Flour - 25kg Sack",
            "category": "ingredient_bulk",
            "quantity": 20,
            "sell_by": "piece",
            "prices": {"Retail": 32.00, "Wholesale": 22.00, "Cost": 14.00},
            "status": "available",
            "description": "[DEMO] All-purpose flour 25kg sack. Remove before going live.",
            "barcode": "2110060000064",
            "attributes": {"type": "All-Purpose Flour"},
        },
    ],
    "furniture": [
        {
            "sku": "DEMO-FRN-001",
            "name": "[DEMO] Ergonomic Office Chair - Black Mesh",
            "category": "seating",
            "quantity": 5,
            "sell_by": "piece",
            "prices": {"Retail": 420.00, "Wholesale": 270.00, "Cost": 145.00},
            "status": "available",
            "description": "[DEMO] Ergonomic mesh office chair with lumbar support. Remove before going live.",
            "barcode": "2120010000018",
            "attributes": {"color": "Black", "material": "Mesh/Metal", "max_load_kg": "120"},
        },
        {
            "sku": "DEMO-FRN-002",
            "name": "[DEMO] Solid Oak Dining Table - 180cm",
            "category": "table_desk",
            "quantity": 2,
            "sell_by": "piece",
            "prices": {"Retail": 1200.00, "Wholesale": 780.00, "Cost": 420.00},
            "status": "available",
            "description": "[DEMO] Solid oak dining table 180x90cm, seats 6. Remove before going live.",
            "barcode": "2120020000025",
            "attributes": {"material": "Solid Oak", "dimensions_cm": "180 x 90 x 76", "seats": "6"},
        },
        {
            "sku": "DEMO-FRN-003",
            "name": "[DEMO] 3-Door Wardrobe with Mirror - White",
            "category": "storage_furniture",
            "quantity": 2,
            "sell_by": "piece",
            "prices": {"Retail": 650.00, "Wholesale": 420.00, "Cost": 220.00},
            "status": "available",
            "description": "[DEMO] 3-door white wardrobe with central mirror. Remove before going live.",
            "barcode": "2120030000032",
            "attributes": {"color": "White", "doors": "3", "dimensions_cm": "150 x 60 x 200"},
        },
        {
            "sku": "DEMO-FRN-004",
            "name": "[DEMO] Floor Lamp - Brass Finish",
            "category": "lighting",
            "quantity": 8,
            "sell_by": "piece",
            "prices": {"Retail": 180.00, "Wholesale": 110.00, "Cost": 55.00},
            "status": "available",
            "description": "[DEMO] Arc floor lamp, brushed brass finish. Remove before going live.",
            "barcode": "2120040000049",
            "attributes": {"height_cm": "165", "bulb": "E27 LED"},
        },
        {
            "sku": "DEMO-FRN-005",
            "name": "[DEMO] Queen Bed Frame - Oak",
            "category": "bed_bedroom",
            "quantity": 10,
            "sell_by": "piece",
            "prices": {"Retail": 520.00, "Wholesale": 340.00, "Cost": 180.00},
            "status": "available",
            "description": "[DEMO] Queen bed frame in solid oak. Remove before going live.",
            "barcode": "2120050000056",
            "attributes": {"size": "Queen", "material": "Solid Oak", "assembly": "true"},
        },
        {
            "sku": "DEMO-FRN-006",
            "name": "[DEMO] Throw Cushion Set - 2pc",
            "category": "soft_furnishing",
            "quantity": 60,
            "sell_by": "piece",
            "prices": {"Retail": 45.00, "Wholesale": 28.00, "Cost": 12.00},
            "status": "available",
            "description": "[DEMO] 2-piece throw cushion set. Remove before going live.",
            "barcode": "2120060000063",
            "attributes": {"pieces": "2", "material": "Cotton Linen", "color": "Sage"},
        },
        {
            "sku": "DEMO-FRN-007",
            "name": "[DEMO] Dinnerware Set - 6 Place Settings",
            "category": "kitchen_dining",
            "quantity": 25,
            "sell_by": "piece",
            "prices": {"Retail": 89.00, "Wholesale": 56.00, "Cost": 26.00},
            "status": "available",
            "description": "[DEMO] Stoneware dinnerware set, 6 place settings. Remove before going live.",
            "barcode": "2120070000070",
            "attributes": {"pieces": "24", "material": "Stoneware"},
        },
        {
            "sku": "DEMO-FRN-008",
            "name": "[DEMO] Patio Dining Set - 4 Seater",
            "category": "outdoor_furniture",
            "quantity": 8,
            "sell_by": "piece",
            "prices": {"Retail": 640.00, "Wholesale": 420.00, "Cost": 230.00},
            "status": "available",
            "description": "[DEMO] 4-seater patio dining set. Remove before going live.",
            "barcode": "2120080000087",
            "attributes": {"material": "Powder-Coated Steel", "assembly": "true"},
        },
    ],
    "gemstones": [
        {
            "sku": "DEMO-DIA-001",
            "name": "[DEMO] Diamond - 1.05ct Round Brilliant",
            "category": "diamond",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 9800.00, "Wholesale": 6500.00, "Cost": 4200.00},
            "status": "available",
            "description": "[DEMO] Example diamond sold by piece. Remove before going live.",
            "barcode": "2130010000013",
            "attributes": {
                "origin_type": "Natural",
                "grade": "F",
                "carat": "1.05",
                "cut": "Excellent",
                "clarity": "VS1",
                "shape": "Round",
                "fluorescence": "None",
                "polish": "Excellent",
                "symmetry": "Excellent",
                "measurements": "6.51 x 6.54 x 4.01",
                "certificate_no": "GIA-1234567890",
                "cert_body": "GIA",
            },
        },
        {
            "sku": "DEMO-RUB-001",
            "name": "[DEMO] Ruby - 2.30ct Oval, Pigeon Blood, Burma",
            "category": "ruby",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 22000.00, "Wholesale": 14000.00, "Cost": 8500.00},
            "status": "available",
            "description": "[DEMO] Example ruby sold by piece. Remove before going live.",
            "barcode": "2130020000020",
            "attributes": {
                "origin": "Burma",
                "carat": "2.30",
                "color": "Pigeon Blood Red",
                "treatment": "Heat",
                "clarity": "VS2",
                "shape": "Oval",
                "measurements": "8.2 x 6.8 x 4.5",
                "certificate_no": "GRS-2024-001234",
                "cert_body": "GRS",
            },
        },
        {
            "sku": "DEMO-SAP-001",
            "name": "[DEMO] Sapphire - 3.15ct Oval, Royal Blue, Kashmir",
            "category": "sapphire",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 34000.00, "Wholesale": 20000.00, "Cost": 12000.00},
            "status": "available",
            "description": "[DEMO] Example sapphire sold by piece. Remove before going live.",
            "barcode": "2130030000037",
            "attributes": {
                "origin": "Kashmir",
                "carat": "3.15",
                "color": "Royal Blue",
                "treatment": "No Heat",
                "clarity": "VS1",
                "shape": "Oval",
                "measurements": "9.1 x 7.4 x 5.2",
                "certificate_no": "Gubelin-2024-5678",
                "cert_body": "Gubelin",
            },
        },
        {
            "sku": "DEMO-EMR-001",
            "name": "[DEMO] Emerald - 1.82ct Oval, Vivid Green, Colombia",
            "category": "emerald",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 15000.00, "Wholesale": 9500.00, "Cost": 5800.00},
            "status": "available",
            "description": "[DEMO] Example emerald sold by piece. Remove before going live.",
            "barcode": "2130040000044",
            "attributes": {
                "origin": "Colombia",
                "carat": "1.82",
                "color": "Vivid Green",
                "treatment": "Minor Oil",
                "clarity": "SI1",
                "shape": "Oval",
                "measurements": "8.0 x 6.2 x 4.8",
                "certificate_no": "AGL-2024-9876",
                "cert_body": "AGL",
            },
        },
        {
            "sku": "DEMO-COL-001",
            "name": "[DEMO] Spinel - 4.50ct Round, Red, Burma",
            "category": "colored_stone",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 8500.00, "Wholesale": 5500.00, "Cost": 3200.00},
            "status": "available",
            "description": "[DEMO] Colored stone sold by piece. Remove before going live.",
            "barcode": "2130050000051",
            "attributes": {
                "stone_type": "Spinel",
                "origin": "Burma",
                "carat": "4.50",
                "color": "Red",
                "treatment": "No Heat",
                "clarity": "VS2",
                "shape": "Round",
                "measurements": "9.8 x 9.7 x 6.3",
                "certificate_no": "GIA-COL-2024-001",
                "cert_body": "GIA",
            },
        },
        {
            "sku": "DEMO-COL-002",
            "name": "[DEMO] Tourmaline Parcel - 38.60ct mixed lot",
            "category": "colored_stone",
            "quantity": 38.60,
            "sell_by": "carat",
            "prices": {"Retail": 38.86, "Wholesale": 24.87, "Cost": 15.03},
            "status": "available",
            "description": "[DEMO] Colored stone parcel priced per carat. Remove before going live.",
            "barcode": "2130060000068",
            "attributes": {
                "stone_type": "Tourmaline",
                "origin": "Brazil",
                "color": "Green",
                "treatment": "Heat",
                "clarity": "SI2",
                "shape": "Mixed",
            },
        },
        {
            "sku": "DEMO-RGH-001",
            "name": "[DEMO] Rough Ruby - 64ct parcel",
            "category": "rough_gemstone",
            "quantity": 64.0,
            "sell_by": "carat",
            "prices": {"Retail": 17.19, "Wholesale": 10.94, "Cost": 6.56},
            "status": "available",
            "description": "[DEMO] Rough gemstone parcel priced per carat. Remove before going live.",
            "barcode": "2130070000075",
            "attributes": {
                "stone_type": "Ruby",
                "origin": "Mozambique",
                "color": "Red",
                "treatment": "None",
                "lot_ref": "LOT-RGHRU-2024-001",
            },
        },
        {
            "sku": "DEMO-MIN-001",
            "name": "[DEMO] Amethyst Cluster - Museum Grade",
            "category": "mineral_specimen",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 550.00, "Wholesale": 320.00, "Cost": 180.00},
            "status": "available",
            "description": "[DEMO] Mineral specimen example. Remove before going live.",
            "barcode": "2130080000082",
            "weight": 1850,
            "weight_unit": "gram",
            "attributes": {
                "mineral": "Amethyst",
                "origin": "Uruguay",
                "dimensions_cm": "18 x 12 x 10",
                "grade": "Museum",
                "condition": "Excellent",
            },
        },
        {
            "sku": "DEMO-PRL-001",
            "name": "[DEMO] South Sea Pearl Strand - 11-12mm",
            "category": "pearl",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 7200.00, "Wholesale": 4500.00, "Cost": 2800.00},
            "status": "available",
            "description": "[DEMO] Pearl strand example. Remove before going live.",
            "barcode": "2130090000099",
            "attributes": {
                "pearl_type": "South Sea",
                "size_mm": "11-12",
                "shape": "Round",
                "color": "White",
                "luster": "High",
                "surface": "Clean",
                "nacre": "Thick",
                "strand_length": "45cm",
            },
        },
        {
            "sku": "DEMO-JWL-001",
            "name": "[DEMO] 18k White Gold Diamond Ring - 0.75ct total",
            "category": "jewelry",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 5500.00, "Wholesale": 3200.00, "Cost": 1800.00},
            "status": "available",
            "description": "[DEMO] Jewelry example. Remove before going live.",
            "barcode": "2130100000106",
            "weight": 4.2,
            "weight_unit": "gram",
            "attributes": {
                "style": "Ring",
                "metal": "18k White Gold",
                "stones": "0.75ct total diamond pave",
                "hallmark": "750",
                "condition": "New",
            },
        },
    ],
    "hardware": [
        {
            "sku": "DEMO-HW-001",
            "name": "[DEMO] 18V Cordless Drill/Driver Kit",
            "category": "power_tool",
            "quantity": 8,
            "sell_by": "piece",
            "prices": {"Retail": 149.00, "Wholesale": 95.00, "Cost": 52.00},
            "status": "available",
            "description": "[DEMO] 18V cordless drill/driver with 2 batteries. Remove before going live.",
            "barcode": "2140010000017",
            "attributes": {"voltage": "18V", "torque_nm": "50", "battery": "2x 2.0Ah Li-Ion"},
        },
        {
            "sku": "DEMO-HW-002",
            "name": "[DEMO] M8 Hex Bolts Stainless - Box of 100",
            "category": "fastener",
            "quantity": 50,
            "sell_by": "piece",
            "prices": {"Retail": 18.00, "Wholesale": 11.00, "Cost": 5.50},
            "status": "available",
            "description": "[DEMO] M8 x 40mm stainless hex bolts, box of 100. Remove before going live.",
            "barcode": "2140020000024",
            "attributes": {"size": "M8 x 40mm", "material": "A2 Stainless", "qty_per_box": "100"},
        },
        {
            "sku": "DEMO-HW-003",
            "name": "[DEMO] Digital Vernier Caliper - 150mm",
            "category": "measuring_instrument",
            "quantity": 15,
            "sell_by": "piece",
            "prices": {"Retail": 35.00, "Wholesale": 22.00, "Cost": 11.00},
            "status": "available",
            "description": "[DEMO] Digital vernier caliper 0-150mm, 0.01mm resolution. Remove before going live.",
            "barcode": "2140030000031",
            "attributes": {"range_mm": "0-150", "resolution_mm": "0.01", "display": "Digital LCD"},
        },
        {
            "sku": "DEMO-HW-004",
            "name": "[DEMO] Safety Hard Hat - Class E White",
            "category": "safety_ppe",
            "quantity": 25,
            "sell_by": "piece",
            "prices": {"Retail": 22.00, "Wholesale": 13.00, "Cost": 6.00},
            "status": "available",
            "description": "[DEMO] Class E adjustable safety hard hat, white. Remove before going live.",
            "barcode": "2140040000048",
            "attributes": {"class": "E", "standard": "ANSI Z89.1"},
        },
        {
            "sku": "DEMO-HW-005",
            "name": "[DEMO] Ratchet Socket Set - 40pc",
            "category": "hand_tool",
            "quantity": 20,
            "sell_by": "piece",
            "prices": {"Retail": 59.00, "Wholesale": 38.00, "Cost": 18.00},
            "status": "available",
            "description": "[DEMO] 40-piece ratchet socket set. Remove before going live.",
            "barcode": "2140050000055",
            "attributes": {"pieces": "40", "drive": "3/8 inch", "material": "Chrome Vanadium"},
        },
        {
            "sku": "DEMO-HW-006",
            "name": "[DEMO] Copper Pipe - 1/2 inch x 3m",
            "category": "pipe_plumbing",
            "quantity": 50,
            "sell_by": "piece",
            "prices": {"Retail": 16.00, "Wholesale": 10.00, "Cost": 5.00},
            "status": "available",
            "description": "[DEMO] Copper pipe 1/2 inch x 3m. Remove before going live.",
            "barcode": "2140060000062",
            "attributes": {"diameter": "1/2 inch", "length_m": "3", "material": "Copper"},
        },
        {
            "sku": "DEMO-HW-007",
            "name": "[DEMO] 13A Socket Outlet - Double",
            "category": "electrical_component",
            "quantity": 80,
            "sell_by": "piece",
            "prices": {"Retail": 9.50, "Wholesale": 6.00, "Cost": 2.80},
            "status": "available",
            "description": "[DEMO] 13A double socket outlet, white. Remove before going live.",
            "barcode": "2140070000079",
            "attributes": {"rating": "13A", "gang": "Double"},
        },
    ],
    "property_rental": [
        {
            "sku": "DEMO-PROP-001",
            "name": "[DEMO] 2-Bedroom Apartment - Monthly Rental",
            "category": "residential_unit",
            "inventory_type": "service",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 2500.00, "Wholesale": 2200.00, "Cost": 1200.00},
            "status": "available",
            "description": "[DEMO] 2-bed apartment monthly rental. Remove before going live.",
            "barcode": "2150010000016",
            "attributes": {"bedrooms": "2", "size_sqm": "75", "floor": "4"},
        },
        {
            "sku": "DEMO-PROP-002",
            "name": "[DEMO] Office Space - 50sqm Monthly",
            "category": "commercial_space",
            "inventory_type": "service",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 3200.00, "Wholesale": 2800.00, "Cost": 1800.00},
            "status": "available",
            "description": "[DEMO] Commercial office space 50sqm monthly. Remove before going live.",
            "barcode": "2150020000023",
            "attributes": {"floor": "2", "furnished": "Yes"},
        },
        {
            "sku": "DEMO-PROP-003",
            "name": "[DEMO] Covered Parking Bay - Monthly",
            "category": "parking_bay",
            "inventory_type": "service",
            "quantity": 3,
            "sell_by": "piece",
            "prices": {"Retail": 150.00, "Wholesale": 120.00, "Cost": 60.00},
            "status": "available",
            "description": "[DEMO] Covered parking bay monthly rental. Remove before going live.",
            "barcode": "2150030000030",
            "attributes": {"bay_type": "Covered", "access": "24/7"},
        },
    ],
    "saas": [
        {
            "sku": "DEMO-SAAS-001",
            "name": "[DEMO] Starter Plan - Monthly Subscription",
            "category": "saas_plan",
            "inventory_type": "service",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 29.00, "Wholesale": 22.00, "Cost": 5.00},
            "status": "available",
            "description": "[DEMO] Starter SaaS plan, up to 5 users. Remove before going live.",
            "barcode": "2160010000015",
            "attributes": {"users": "5", "billing": "Monthly"},
        },
        {
            "sku": "DEMO-SAAS-002",
            "name": "[DEMO] Professional Plan - Annual Subscription",
            "category": "saas_plan",
            "inventory_type": "service",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 990.00, "Wholesale": 750.00, "Cost": 120.00},
            "status": "available",
            "description": "[DEMO] Professional plan annual, up to 25 users. Remove before going live.",
            "barcode": "2160020000022",
            "attributes": {"users": "25", "billing": "Annual"},
        },
        {
            "sku": "DEMO-SAAS-003",
            "name": "[DEMO] API Add-On - 1M Calls/Month",
            "category": "software_addon",
            "inventory_type": "service",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 49.00, "Wholesale": 38.00, "Cost": 8.00},
            "status": "available",
            "description": "[DEMO] API add-on, 1 million calls per month. Remove before going live.",
            "barcode": "2160030000039",
            "attributes": {"calls_per_month": "1,000,000", "billing": "Monthly", "overage": "Per 1k calls"},
        },
        {
            "sku": "DEMO-SAAS-004",
            "name": "[DEMO] Desktop App License - Perpetual",
            "category": "software_license",
            "inventory_type": "service",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 299.00, "Wholesale": 240.00, "Cost": 40.00},
            "status": "available",
            "description": "[DEMO] Perpetual desktop application license. Remove before going live.",
            "barcode": "2160040000046",
            "attributes": {"license_type": "Perpetual", "seats": "1", "platform": "Windows", "activation_method": "License Key"},
        },
    ],
    "watches": [
        {
            "sku": "DEMO-WCH-001",
            "name": "[DEMO] Swiss Automatic Watch - 40mm Steel",
            "category": "watch",
            "quantity": 2,
            "sell_by": "piece",
            "prices": {"Retail": 3800.00, "Wholesale": 2500.00, "Cost": 1400.00},
            "status": "available",
            "description": "[DEMO] Swiss automatic movement, 40mm stainless steel. Remove before going live.",
            "barcode": "2170010000014",
            "attributes": {"movement": "Swiss Automatic", "case_mm": "40", "water_resist_m": "100"},
        },
        {
            "sku": "DEMO-WCH-002",
            "name": "[DEMO] Leather Watch Strap - 20mm Brown",
            "category": "watch_strap",
            "quantity": 20,
            "sell_by": "piece",
            "prices": {"Retail": 85.00, "Wholesale": 52.00, "Cost": 22.00},
            "status": "available",
            "description": "[DEMO] 20mm genuine leather watch strap, brown. Remove before going live.",
            "barcode": "2170020000021",
            "attributes": {"width_mm": "20", "color": "Brown", "material": "Genuine Leather"},
        },
        {
            "sku": "DEMO-WCH-003",
            "name": "[DEMO] Luxury Fountain Pen - 18k Gold Nib",
            "category": "fine_writing_instrument",
            "quantity": 3,
            "sell_by": "piece",
            "prices": {"Retail": 650.00, "Wholesale": 420.00, "Cost": 200.00},
            "status": "available",
            "description": "[DEMO] Luxury fountain pen with 18k gold nib. Remove before going live.",
            "barcode": "2170030000038",
            "attributes": {"nib_material": "18k Gold", "nib_size": "Medium", "filling": "Cartridge/Converter"},
        },
        {
            "sku": "DEMO-WCH-004",
            "name": "[DEMO] Diamond Bracelet - 18k White Gold",
            "category": "jewelry",
            "quantity": 1,
            "sell_by": "piece",
            "prices": {"Retail": 4200.00, "Wholesale": 2800.00, "Cost": 1500.00},
            "status": "available",
            "description": "[DEMO] 18k white gold diamond tennis bracelet. Remove before going live.",
            "barcode": "2170040000045",
            "attributes": {"metal": "18k White Gold", "total_ct": "2.0", "length_cm": "18"},
        },
    ],
    "wine_spirits": [
        {
            "sku": "DEMO-W&S-001",
            "name": "[DEMO] Bordeaux Rouge - 750ml Bottle",
            "category": "wine",
            "quantity": 24,
            "sell_by": "piece",
            "prices": {"Retail": 28.00, "Wholesale": 18.00, "Cost": 10.00},
            "status": "available",
            "description": "[DEMO] Bordeaux red wine, 750ml bottle. Remove before going live.",
            "barcode": "2180010000018",
            "attributes": {"region": "Bordeaux, France", "vintage": "2021"},
        },
        {
            "sku": "DEMO-W&S-002",
            "name": "[DEMO] Single Malt Scotch Whisky 12yr - 700ml",
            "category": "spirit",
            "quantity": 12,
            "sell_by": "piece",
            "prices": {"Retail": 65.00, "Wholesale": 42.00, "Cost": 25.00},
            "status": "available",
            "description": "[DEMO] 12-year single malt Scotch whisky 700ml. Remove before going live.",
            "barcode": "2180020000025",
            "attributes": {"age_years": "12", "abv_pct": "43"},
        },
        {
            "sku": "DEMO-W&S-003",
            "name": "[DEMO] Craft IPA Beer - 330ml Can x24",
            "category": "beer",
            "quantity": 20,
            "sell_by": "piece",
            "prices": {"Retail": 38.00, "Wholesale": 24.00, "Cost": 13.00},
            "status": "available",
            "description": "[DEMO] Craft IPA beer 330ml cans, 24-pack. Remove before going live.",
            "barcode": "2180030000032",
            "attributes": {"style": "IPA", "abv_pct": "6.5", "cans_per_case": "24"},
        },
        {
            "sku": "DEMO-W&S-004",
            "name": "[DEMO] Champagne Brut NV - 750ml",
            "category": "wine",
            "quantity": 6,
            "sell_by": "piece",
            "prices": {"Retail": 55.00, "Wholesale": 36.00, "Cost": 22.00},
            "status": "available",
            "description": "[DEMO] Non-vintage Brut Champagne 750ml. Remove before going live.",
            "barcode": "2180040000049",
            "attributes": {"region": "Champagne, France", "dosage": "Brut"},
        },
    ],
    "nonprofit": [
        {
            "sku": "DEMO-NP-001",
            "name": "[DEMO] Annual Membership - Individual",
            "category": "membership",
            "inventory_type": "service",
            "quantity": 500,
            "sell_by": "piece",
            "prices": {"Retail": 60.00, "Wholesale": 60.00, "Cost": 0.00},
            "status": "available",
            "description": "[DEMO] Individual membership for one year. Remove before going live.",
            "barcode": "2190010000010",
            "attributes": {"membership_term": "Annual", "membership_level": "Individual"},
        },
        {
            "sku": "DEMO-NP-002",
            "name": "[DEMO] Annual Membership - Family",
            "category": "membership",
            "inventory_type": "service",
            "quantity": 500,
            "sell_by": "piece",
            "prices": {"Retail": 120.00, "Wholesale": 120.00, "Cost": 0.00},
            "status": "available",
            "description": "[DEMO] Family membership for one year, two adults and their children. Remove before going live.",
            "barcode": "2190020000024",
            "attributes": {"membership_term": "Annual", "membership_level": "Family"},
        },
        {
            "sku": "DEMO-NP-003",
            "name": "[DEMO] Lifetime Membership",
            "category": "membership",
            "inventory_type": "service",
            "quantity": 100,
            "sell_by": "piece",
            "prices": {"Retail": 1200.00, "Wholesale": 1200.00, "Cost": 0.00},
            "status": "available",
            "description": "[DEMO] Lifetime membership, paid once. Remove before going live.",
            "barcode": "2190030000038",
            "attributes": {"membership_term": "Lifetime", "membership_level": "Individual"},
        },
        {
            "sku": "DEMO-NP-004",
            "name": "[DEMO] General Donation",
            "category": "donation",
            "inventory_type": "service",
            "quantity": 1000,
            "sell_by": "piece",
            "prices": {"Retail": 50.00, "Wholesale": 50.00, "Cost": 0.00},
            "status": "available",
            "description": "[DEMO] A gift to the general work of the organization. Remove before going live.",
            "barcode": "2190040000042",
            "attributes": {"gift_type": "One-off"},
        },
        {
            "sku": "DEMO-NP-005",
            "name": "[DEMO] Building Appeal Donation",
            "category": "donation",
            "inventory_type": "service",
            "quantity": 1000,
            "sell_by": "piece",
            "prices": {"Retail": 250.00, "Wholesale": 250.00, "Cost": 0.00},
            "status": "available",
            "description": "[DEMO] A gift to the building appeal. Remove before going live.",
            "barcode": "2190050000056",
            "attributes": {"gift_type": "Appeal", "campaign": "Building Appeal"},
        },
        {
            "sku": "DEMO-NP-006",
            "name": "[DEMO] Annual Dinner Ticket",
            "category": "event_ticket",
            "inventory_type": "service",
            "quantity": 120,
            "sell_by": "piece",
            "prices": {"Retail": 85.00, "Wholesale": 85.00, "Cost": 0.00},
            "status": "available",
            "description": "[DEMO] One seat at the annual fundraising dinner. Remove before going live.",
            "barcode": "2190060000060",
            "attributes": {"event_name": "Annual Dinner", "ticket_type": "Standard"},
        },
    ],
}


# Industry-specific payment terms
_VERTICAL_PAYMENT_TERMS: dict[str, list[dict]] = {
    "gemstones": [
        {"name": "Pay in Advance", "days": 0, "description": "Full payment before shipment"},
        {"name": "Deposit (50%)", "days": 0, "description": "50% deposit, balance on delivery"},
        {"name": "Cash on Delivery", "days": 0, "description": "Payment on receipt"},
        {"name": "Net 30", "days": 30, "description": "Due within 30 days"},
        {"name": "Net 60", "days": 60, "description": "Due within 60 days"},
        {"name": "Consignment 90", "days": 90, "description": "Consignment terms, settle within 90 days"},
    ],
    "food_beverage": [
        {"name": "Pay in Advance", "days": 0, "description": "Prepayment required"},
        {"name": "Cash on Delivery", "days": 0, "description": "Payment on receipt"},
        {"name": "Net 7", "days": 7, "description": "Due within 7 days"},
        {"name": "Net 14", "days": 14, "description": "Due within 14 days"},
        {"name": "Net 30", "days": 30, "description": "Due within 30 days"},
    ],
    "agricultural": [
        {"name": "Pay in Advance", "days": 0, "description": "Prepayment for seasonal goods"},
        {"name": "Cash on Delivery", "days": 0, "description": "Payment at harvest/delivery"},
        {"name": "Net 14", "days": 14, "description": "Due within 14 days"},
        {"name": "Net 30", "days": 30, "description": "Due within 30 days"},
        {"name": "Net 60", "days": 60, "description": "Seasonal credit terms"},
    ],
    "automotive": [
        {"name": "Pay in Advance", "days": 0, "description": "Prepayment on order"},
        {"name": "Deposit (50%)", "days": 0, "description": "50% deposit, balance on delivery"},
        {"name": "Net 30", "days": 30, "description": "Due within 30 days"},
        {"name": "Net 45", "days": 45, "description": "Due within 45 days"},
        {"name": "Net 60", "days": 60, "description": "Due within 60 days"},
    ],
    "electronics": [
        {"name": "Pay in Advance", "days": 0, "description": "Prepayment required"},
        {"name": "Net 15", "days": 15, "description": "Due within 15 days"},
        {"name": "Net 30", "days": 30, "description": "Due within 30 days"},
        {"name": "Net 45", "days": 45, "description": "Due within 45 days"},
    ],
    "fashion": [
        {"name": "Pay in Advance", "days": 0, "description": "Prepayment on order"},
        {"name": "Deposit (50%)", "days": 0, "description": "50% deposit, balance on shipment"},
        {"name": "Net 30", "days": 30, "description": "Due within 30 days"},
        {"name": "Net 60", "days": 60, "description": "Due within 60 days"},
        {"name": "Consignment 60", "days": 60, "description": "Consignment, settle within 60 days"},
    ],
    "nonprofit": [
        {"name": "Due on Receipt", "days": 0, "description": "Due when received"},
        {"name": "Membership Renewal", "days": 30, "description": "Membership dues, due within 30 days of renewal"},
        {"name": "Net 14", "days": 14, "description": "Due within 14 days"},
        {"name": "Net 30", "days": 30, "description": "Due within 30 days"},
    ],
    "hardware": [
        {"name": "Cash on Delivery", "days": 0, "description": "Payment on receipt"},
        {"name": "Net 15", "days": 15, "description": "Due within 15 days"},
        {"name": "Net 30", "days": 30, "description": "Due within 30 days"},
        {"name": "Net 60", "days": 60, "description": "Due within 60 days"},
    ],
}

# Industry-specific T&C templates (verticals without a specific entry use defaults)
_VERTICAL_TERMS_CONDITIONS: dict[str, list[dict]] = {
    "gemstones": [
        {"name": "Gemstone Sales Terms", "text": "All gemstones sold as described. Certification documents provided where applicable.", "doc_types": ["invoice", "receipt", "credit_note"], "default_for": ["invoice", "receipt", "credit_note"]},
        {"name": "Gemstone Consignment Out Terms", "text": "Consigned stones remain property of the consignor. Must be stored in a secure facility. Insurance is the consignee's responsibility.", "doc_types": ["memo"], "default_for": ["memo"]},
        {"name": "Gemstone Consignment In Terms", "text": "Consigned stones remain property of the consignor. Settlement within agreed terms or return of goods.", "doc_types": ["consignment_in"], "default_for": ["consignment_in"]},
        {"name": "Gemstone Purchase Terms", "text": "Stones must match the agreed grade, weight, and certification.", "doc_types": ["purchase_order", "bill"], "default_for": ["purchase_order", "bill"]},
    ],
    "nonprofit": [
        {"name": "Membership and Donation Terms", "text": "Membership runs for the period shown and renews unless cancelled before the renewal date. Donations are gifts and are refunded only when made in error. Event tickets are not refundable.", "doc_types": ["invoice", "receipt", "credit_note"], "default_for": ["invoice", "receipt", "credit_note"]},
        {"name": "Standard Purchase Terms", "text": "Goods and services must conform to agreed specifications.", "doc_types": ["purchase_order", "bill", "debit_note"], "default_for": ["purchase_order", "bill", "debit_note"]},
    ],
    "food_beverage": [
        {"name": "F&B Sales Terms", "text": "All products sold meet applicable food safety standards.", "doc_types": ["invoice", "receipt", "credit_note"], "default_for": ["invoice", "receipt", "credit_note"]},
        {"name": "F&B Purchase Terms", "text": "Products must meet agreed quality and safety standards.", "doc_types": ["purchase_order", "bill"], "default_for": ["purchase_order", "bill"]},
    ],
}


def payment_terms_for(vertical: str | None) -> list[dict]:
    """The system default payment terms for a business type (generic when it has none)."""
    return deepcopy(_VERTICAL_PAYMENT_TERMS.get(vertical or "", DEFAULT_PAYMENT_TERMS))


def terms_conditions_for(vertical: str | None) -> list[dict]:
    """The system default T&C templates for a business type (generic when it has none)."""
    return normalize_terms_templates(_VERTICAL_TERMS_CONDITIONS.get(vertical or "", _DEFAULT_TERMS_CONDITIONS))


# The generic payment terms companies were set up with before Net 90 joined the list.
# A company still holding it never edited it.
_EARLIER_GENERIC_PAYMENT_TERMS = [t for t in DEFAULT_PAYMENT_TERMS if t["name"] != "Net 90"]

# (settings key, default getter, normaliser, seeded when missing, earlier system
# values). Purchasing payment terms are copied from the sales terms on first use,
# so a missing list is left for that copy instead of being seeded here.
_DEFAULT_GETTERS = (
    ("payment_terms", payment_terms_for, deepcopy, True, [_EARLIER_GENERIC_PAYMENT_TERMS]),
    ("purchasing_payment_terms", payment_terms_for, deepcopy, False, [_EARLIER_GENERIC_PAYMENT_TERMS]),
    ("terms_conditions", terms_conditions_for, normalize_terms_templates, True, []),
)


def reconcile_vertical_defaults(settings: dict, previous_vertical: str | None, target_vertical: str | None) -> dict:
    """Move system-owned payment terms and T&C templates to the target business type.

    A list is still system-owned when it equals the generic defaults (current or
    earlier) or the previous business type's defaults, or when it is missing and
    seeded from the defaults. Those become the target's defaults; anything the user
    edited is kept."""
    out = dict(settings)
    for key, getter, normalize, seed_missing, earlier in _DEFAULT_GETTERS:
        current = out.get(key)
        if current is None:
            untouched = seed_missing
        else:
            system = [getter(None), getter(previous_vertical), *earlier]
            untouched = normalize(current) in [normalize(v) for v in system]
        if untouched:
            out[key] = getter(target_vertical)
    return out


# The operation the sample stock is booked and removed under. It names no sample item:
# a record mentioning one marks that item used (_untouched_demo_items).
_SAMPLE_STOCK = "sample-stock"


async def follow_books_currency(session: AsyncSession, company_id: uuid.UUID, keys, currency: str) -> None:
    """Keep the sample documents a module seeded (each named by the idempotency key of its
    doc.created) in the books' currency. Their amounts are sample figures, like the sample
    stock's, so a currency set before the company keeps books of its own re-labels them;
    any journals they posted already hold the same figures at a rate of one."""
    from celerp.events.engine import find_event_by_idempotency
    from celerp.models.projections import Projection

    for key in keys:
        created = await find_event_by_idempotency(session, company_id, key)
        if created is None:
            continue
        row = await session.get(Projection, {"company_id": company_id, "entity_id": created.entity_id})
        held = str(((row.state if row else None) or {}).get("currency") or currency).upper()
        if held == currency:
            continue
        await emit_event(session, company_id=company_id, entity_id=created.entity_id, entity_type="doc",
                         event_type="doc.updated",
                         data={"fields_changed": {"currency": {"old": held, "new": currency}}},
                         actor_id=None, location_id=None, source=DEMO_SOURCE,
                         idempotency_key=f"{key}:currency:{currency}:{uuid.uuid4().hex[:8]}")
    await session.flush()


async def has_own_books(session: AsyncSession, company_id: uuid.UUID) -> bool:
    """True once the company has posted a journal entry of its own, any entry other
    than the sample stock setup booked, the removal of those samples, or the entry of
    a sample document a module seeded (a document created with DEMO_SOURCE). An
    entry posted and later voided was posted: its void keeps it in the books."""
    import sqlalchemy as sa
    from sqlalchemy.orm import aliased
    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection

    created = aliased(LedgerEntry)
    operation = sa.func.coalesce(LedgerEntry.metadata_["operation"].as_string(), "")
    doc_id = sa.func.coalesce(LedgerEntry.metadata_["doc_id"].as_string(), "")
    sample_docs = sa.select(created.entity_id).where(
        created.company_id == company_id, created.event_type == "doc.created", created.source == DEMO_SOURCE)
    return (await session.scalar(sa.select(Projection.entity_id).join(LedgerEntry, sa.and_(
        LedgerEntry.company_id == Projection.company_id, LedgerEntry.entity_id == Projection.entity_id,
        LedgerEntry.event_type == "acc.journal_entry.created",
    )).where(
        Projection.company_id == company_id,
        Projection.entity_type == "journal_entry",
        Projection.state["status"].as_string().in_(("posted", "void")),
        operation != _SAMPLE_STOCK,
        doc_id.not_in(sample_docs),
    ).limit(1))) is not None


async def demo_item_ids(session: AsyncSession, company_id: uuid.UUID) -> list[str]:
    """Every item the demo seeder created for the company, touched or not."""
    import sqlalchemy as sa
    from celerp.models.ledger import LedgerEntry

    return list((await session.execute(
        sa.select(LedgerEntry.entity_id).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_type == "item",
            LedgerEntry.source == DEMO_SOURCE,
        ).distinct()
    )).scalars().all())


async def _not_sample_fixtures(session: AsyncSession, company_id: uuid.UUID, entity_ids: list[str]) -> set[str]:
    """The given ids holding a ledger row that is not a sample fixture: anything other
    than a row the demo seeder wrote or the books recording where its stock sits."""
    import sqlalchemy as sa
    from celerp.models.ledger import LedgerEntry
    from celerp.services.lot_origin import KEPT, RECORDED

    return set((await session.execute(
        sa.select(LedgerEntry.entity_id).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_id.in_(entity_ids),
            LedgerEntry.source != DEMO_SOURCE,
            LedgerEntry.event_type.not_in((RECORDED, KEPT)),
        ).distinct()
    )).scalars().all())


async def delete_demo_items(session: AsyncSession, company_id: uuid.UUID, entity_ids: list[str]) -> None:
    """Remove the given sample items completely: their projection and every ledger row,
    after taking the stock they hold off the books (lot_origin.remove_opening_lots).

    Only sample fixtures go: an item holding any other record is refused
    (``demo.not_sample_fixture``), and so is one with history inside the locked period
    (item_erasure.require_unlocked_history). Runs inside the caller's transaction and does
    not commit."""
    from fastapi import HTTPException

    from celerp.accounting_roles import refusal
    from celerp.services.item_erasure import erase_items, require_unlocked_history
    from celerp.services.lot_origin import remove_opening_lots

    if not entity_ids:
        return
    other = await _not_sample_fixtures(session, company_id, entity_ids)
    if other:
        raise HTTPException(status_code=409, detail=refusal(
            "demo.not_sample_fixture",
            f"Nothing was erased. {len(other)} of the selected items hold records that are not sample "
            "data, so they are not removed as samples. Open each item and use Delete, Archive or "
            "Write Off Stock instead.",
            count=len(other)))
    await require_unlocked_history(session, company_id, entity_ids)
    await remove_opening_lots(session, company_id, entity_ids, None, _SAMPLE_STOCK)
    await erase_items(session, company_id, entity_ids)


async def _untouched_demo_items(session: AsyncSession, company_id: uuid.UUID, entity_ids: list[str]) -> list[str]:
    """The demo items that are still exactly as seeded and used nowhere.

    An item is touched when any of its ledger rows came from somewhere other than
    the demo seeder, the books recording where its stock sits aside, and used when
    another record (a document line, a movement, a note) mentions its id or its SKU
    (item_erasure.depended_on)."""
    import sqlalchemy as sa
    from celerp.models.projections import Projection
    from celerp.services.item_erasure import depended_on

    touched = await _not_sample_fixtures(session, company_id, entity_ids)
    skus = dict((await session.execute(
        sa.select(Projection.entity_id, Projection.state["sku"].as_string()).where(
            Projection.company_id == company_id, Projection.entity_id.in_(entity_ids),
        )
    )).all())
    used = await depended_on(session, company_id, {
        eid: [eid] + ([f'"{skus[eid]}"'] if skus.get(eid) else []) for eid in entity_ids})
    return [eid for eid in entity_ids if eid not in touched and eid not in used]


async def untouched_demo_item_ids(session: AsyncSession, company_id: uuid.UUID) -> list[str]:
    """The demo items the company can still remove as samples: seeded by setup and
    never edited or used since. Backs the item list's ``filter=demo``."""
    demo_ids = await demo_item_ids(session, company_id)
    return await _untouched_demo_items(session, company_id, demo_ids) if demo_ids else []


async def delete_untouched_demo_items(session: AsyncSession, company_id: uuid.UUID) -> tuple[int, int]:
    """Delete the demo items the user never edited or used; the rest stay as they are.
    A sample with history inside the locked period stays too, since erasing it would
    change the locked books (item_erasure.locked_history).

    Runs inside the caller's transaction and does not commit. Returns how many demo
    items were deleted and how many were kept.

    The items are locked before they are checked, so an edit either commits first and
    the check sees it (the item is kept), or waits and finds the item gone."""
    from celerp.services.company_lock import lock_projections
    from celerp.services.item_erasure import locked_history

    demo_ids = await demo_item_ids(session, company_id)
    await lock_projections(session, company_id, demo_ids)
    removable = await _untouched_demo_items(session, company_id, demo_ids) if demo_ids else []
    _lock, locked = await locked_history(session, company_id, removable)
    removable = [eid for eid in removable if eid not in locked]
    await delete_demo_items(session, company_id, removable)
    return len(removable), len(demo_ids) - len(removable)


async def replace_demo_items(
    session: AsyncSession,
    company_id: uuid.UUID,
    actor_id: uuid.UUID,
    vertical: str | None,
) -> dict[str, int]:
    """Swap the company's untouched demo inventory for the given business type's set.

    Demo items the user edited or used anywhere are kept as they are. When at
    least one demo item was replaced, the new type's set is seeded, minus any SKU a
    kept item still holds. A company with no demo items left (for example after
    its first import) gets none back. Runs inside the caller's transaction and does
    not commit. Returns how many demo items were replaced and how many were kept."""
    import sqlalchemy as sa
    from celerp.models.company import Location
    from celerp.projections.engine import ProjectionEngine

    if not ProjectionEngine.replayable("item.created"):
        return {"replaced": 0, "kept": 0}  # demo items change only through the loaded Inventory module
    replaced, kept = await delete_untouched_demo_items(session, company_id)
    if replaced:
        default_location = (await session.execute(
            sa.select(Location).where(Location.company_id == company_id, Location.is_default == True).limit(1)  # noqa: E712
        )).scalars().first()
        await seed_demo_items(session, company_id, actor_id, vertical=vertical,
                              default_location_id=default_location.id if default_location else None)
    return {"replaced": replaced, "kept": kept}


async def _skus_in_use(session: AsyncSession, company_id: uuid.UUID, skus: list[str]) -> set[str]:
    import sqlalchemy as sa
    from celerp.models.projections import Projection

    sku = Projection.state["sku"].as_string()
    return set((await session.execute(
        sa.select(sku).where(
            Projection.company_id == company_id,
            Projection.entity_type == "item",
            sku.in_(skus),
        )
    )).scalars().all())


async def seed_demo_items(
    session: AsyncSession,
    company_id: uuid.UUID,
    actor_id: uuid.UUID,
    vertical: str | None = None,
    default_location_id: uuid.UUID | None = None,
) -> None:
    """Seed default price lists in company settings, the modules' own sample records (the
    demo_records slot) and then vertical-aware demo items, so the items are the newest activity.

    A demo SKU already held by an item is skipped, so seeding never duplicates a SKU.
    The stock seeded is booked as opening stock (lot_origin.recognize_opening_lots)."""
    from celerp.modules.slots import fire_lifecycle
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import locked_company

    # Seed default price lists into company settings if not already set
    company = await locked_company(session, company_id)
    if company is not None:
        settings = dict(company.settings or {})
        if "price_lists" not in settings:
            settings["price_lists"] = price_lists_in({})
        if "default_price_list" not in settings:
            settings["default_price_list"] = "Retail"
        # Seed payment terms and T&C templates if not already set
        if "payment_terms" not in settings:
            settings["payment_terms"] = payment_terms_for(vertical)
        if "terms_conditions" not in settings:
            settings["terms_conditions"] = terms_conditions_for(vertical)
        company.settings = settings
    await fire_lifecycle("demo_records", session=session, company_id=company_id, user_id=actor_id)
    # Starter items are written only through the loaded Inventory module.
    if ProjectionEngine.replayable("item.created"):
        await _seed_items(session, company_id, actor_id, vertical, default_location_id,
                          dict(company.settings or {}) if company is not None else {})


async def _seed_items(session: AsyncSession, company_id: uuid.UUID, actor_id: uuid.UUID,
                      vertical: str | None, default_location_id: uuid.UUID | None, settings: dict) -> None:
    """Write the starter items, each with only the attributes its category defines in this
    company (field_schema.out_of_category_keys), so a category the user customised before
    choosing the type never refuses the setup."""
    from celerp.services.field_schema import out_of_category_keys
    from celerp.services.lot_origin import recognize_opening_lots
    from celerp.services.units import build_unit_map, get_company_units
    from celerp_inventory.services import resolve_item_amounts

    unit_map = build_unit_map(await get_company_units(session, company_id))

    items = _VERTICAL_ITEMS.get(vertical or "", _GENERIC_ITEMS) if vertical else _GENERIC_ITEMS
    taken = await _skus_in_use(session, company_id, [data["sku"] for data in items])
    seeded: list[str] = []
    for data in items:
        sku = data["sku"]
        if sku in taken:
            continue
        entity_id = f"item:demo-{uuid.uuid4()}"
        prices = data.get("prices") or {}
        # Build price fields keyed by lowercase price list name + "_price", carried in the
        # item.created payload so each price lands on the item as it is created.
        price_fields = {
            f"{pl_name.lower()}_price": to_float(pv)
            for pl_name, pv in prices.items()
            if pv is not None
        }
        category = data.get("category", "General")
        misfits = out_of_category_keys(settings, category)
        payload = {
            "sku": sku,
            "name": data["name"],
            "category": category,
            "inventory_type": data.get("inventory_type"),
            "quantity": data.get("quantity", 1),
            "status": data.get("status", "available"),
            "sell_by": data.get("sell_by"),
            "weight": data.get("weight"),
            "weight_unit": data.get("weight_unit"),
            "description": data.get("description", ""),
            "barcode": data.get("barcode"),
            "allow_splitting": data.get("allow_splitting", True),
            "attributes": {k: v for k, v in (data.get("attributes") or {}).items() if k not in misfits},
            **price_fields,
        }
        if default_location_id is not None:
            payload["location_id"] = str(default_location_id)
        # Strip None values to keep event data clean
        payload = {k: v for k, v in payload.items() if v is not None}
        # Sold by weight, the item weighs its quantity, in the unit it is sold by.
        payload.update(resolve_item_amounts(
            {}, {k: payload[k] for k in ("sell_by", "quantity", "weight") if k in payload}, unit_map))
        entry = await emit_event(
            session,
            company_id=company_id,
            entity_id=entity_id,
            entity_type="item",
            event_type="item.created",
            data=payload,
            actor_id=actor_id,
            location_id=default_location_id,
            source=DEMO_SOURCE,
            idempotency_key=f"demo:item:{company_id}:{sku}",
        )
        seeded.append(entry.entity_id)
    await recognize_opening_lots(session, company_id, seeded, actor_id, _SAMPLE_STOCK)


async def seed_self_contacts(
    session: AsyncSession,
    company_id: uuid.UUID,
    actor_id: uuid.UUID,
    person_name: str,
    company_name: str,
    email: str,
) -> None:
    """Seed the company's own contact as ONE record.

    The company is its own customer AND vendor, so it gets a single contact typed `both` and flagged
    `is_self`. `both` is already routed into both the customer and vendor pickers (see
    `CONTACT_TYPE_FILTER`), so this one record appears wherever either is expected and editing it edits
    every context at once - no duplicated, divergeable records. The id is cached on
    `company.settings.self_contact_id` so the Company Details page can load it directly.

    Called from both the initial registration flow and the create-additional-company flow.
    """
    import logging as _logging
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import locked_company
    _log = _logging.getLogger(__name__)

    if not ProjectionEngine.replayable("crm.contact.created"):
        return  # the own contact is written only through the loaded Contacts module
    entity_id = f"contact:{uuid.uuid4()}"
    try:
        await emit_event(
            session,
            company_id=company_id,
            entity_id=entity_id,
            entity_type="contact",
            event_type="crm.contact.created",
            data={
                "name": person_name,
                "company_name": company_name,
                "email": email,
                "contact_type": "both",
                "is_self": True,
            },
            actor_id=actor_id,
            location_id=None,
            source="registration",
            idempotency_key=f"reg:contact:self:{company_id}",
            metadata_={},
        )
    except Exception as exc:
        _log.warning("seed_self_contacts failed (non-fatal): %s", exc)
        return

    # Cache the self-contact id for a direct (no-scan) lookup by the Company Details page.
    try:
        company = await locked_company(session, company_id)
        if company is not None:
            company.settings = {**(company.settings or {}), "self_contact_id": entity_id}
    except Exception as exc:
        _log.warning("seed_self_contacts settings cache failed (non-fatal): %s", exc)
