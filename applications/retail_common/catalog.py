"""Deterministic product descriptions shared by both stores and the encoder."""

from decimal import Decimal

CATEGORIES = ("Travel", "Kitchen", "Office", "Audio")
ITEMS = (
    ("Hiking backpack", "carry camping gear on long mountain trails"),
    ("Insulated flask", "keep coffee hot during a trip"),
    ("Sleeping bag", "stay warm overnight in a tent"),
    ("Rain jacket", "stay dry while walking outdoors"),
    ("Chef knife", "slice vegetables and prepare meals"),
    ("Cast iron pan", "sear steak and bake bread"),
    ("Tea kettle", "boil water for tea or coffee"),
    ("Mixing bowl", "whisk eggs and mix cake batter"),
    ("Desk lamp", "read at night with adjustable lighting"),
    ("Laptop stand", "raise a computer screen to eye level"),
    ("Wireless mouse", "navigate documents without cables"),
    ("Notebook", "write meeting notes and sketch ideas"),
    ("Studio headphones", "listen to music without background noise"),
    ("Portable speaker", "play music outdoors with friends"),
    ("USB microphone", "record podcasts and clear speech"),
    ("Sport earbuds", "listen to a playlist while running"),
)
PROMPTS = (
    "a bag for a mountain hike",
    "noise cancelling headphones for music",
    "equipment to cook a meal",
    "a light for reading books",
    "how to make hot tea",
    "recording a podcast",
)


def product(key):
    name, use = ITEMS[(key - 1) % len(ITEMS)]
    color = ("navy", "red", "green", "black", "ivory", "teal", "silver", "orange")[
        (key - 1) // 16 % 8
    ]
    line = ("Travel", "Classic", "Compact", "Professional")[(key - 1) // 128 % 4]
    title = f"{line} {name} in {color}"
    return (
        (key - 1) % 16 // 4 + 1,
        title,
        f"{title}. Designed to {use}.",
        Decimal(500 + key * 137 % 18000) / 100,
    )
