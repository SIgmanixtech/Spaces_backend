"""A property's address on one line, as agreements print it."""

from app.models.property import Property


def full_address(prop: Property | None) -> str | None:
    """Street, locality, area, city, district, state and PIN, leaving out empty parts. A
    district named like its city (Hyderabad, Hyderabad) is printed once. A property without
    the details added in migration 0029 prints exactly as it did before."""
    if prop is None:
        return None
    district = prop.district
    if district and district.strip().casefold() == prop.city.strip().casefold():
        district = None
    parts = (
        prop.address,
        prop.address_line2,
        prop.locality,
        prop.area_name,
        prop.city,
        district,
        prop.state,
        prop.postal_code,
    )
    return ", ".join(p for p in parts if p)
