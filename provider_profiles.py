"""Provider-specific text and settings shared by the packaging and NetCDF scripts.

Each littoral cell's catalog entry names a 'provider' (e.g. 'DOGAMI-NANOOS' or
'WA-ECOLOGY').  Anything that differs between data providers -- program names,
README wording, NetCDF creator/contributor attributes, and how the
measurement_approach column is assigned -- lives here so that no
Oregon-specific text leaks into Washington packages (or vice versa).

Organization-level contact details (address, email, abstract, accuracy) are
still read from each cell's FGDC XML in metadata/, which remains the single
source of truth for those fields.
"""

from __future__ import annotations

from datetime import date
from typing import Any

# Human-readable names for the NAD83 State Plane projections used in the
# catalog, keyed by the numeric EPSG code as a string.
PROJECTION_NAMES = {
    "32126": "NAD83 Oregon State Plane North",
    "32127": "NAD83 Oregon State Plane South",
    "32148": "NAD83 Washington State Plane North",
    "32149": "NAD83 Washington State Plane South",
}


def projection_name(epsg_code: str | int) -> str:
    """Return the readable projection name for 'epsg:32126', '32126' or 32126."""
    code = str(epsg_code).lower().replace("epsg:", "").lstrip("0")
    return PROJECTION_NAMES.get(code, f"EPSG:{code}")


PROVIDER_PROFILES: dict[str, dict[str, Any]] = {
    "DOGAMI-NANOOS": {
        # README (bagit_README_template.md tokens)
        "program_title": (
            "DOGAMI-NANOOS Oregon Beach and Shoreline Mapping Analysis Program (OBSMAP)"
        ),
        "organization_links": (
            "- DOGAMI: Oregon Department of Geological and Mineral Industries, "
            "[https://www.oregongeology.org](https://www.oregongeology.org)"
        ),
        "region": "the Oregon coast",
        "methods": (
            "Easting, northing and surface elevation were measured at each survey point. "
            "From late Summer 1997 through Summer 2002, data was generated from profiles "
            "interpolated from an airborne LIDAR survey. Surveys using Real-Time Kinematic "
            "Differential Global Positioning System (RTK-DGPS) instruments started in "
            "October 2004."
        ),
        "projection_intro": (
            "Spatial coordinates used in DOGAMI-NANOOS Oregon Beach and Shoreline Mapping "
            "Analysis Program datasets are encoded in one of two projections: NAD83 Oregon "
            "State Plane North ([EPSG:32126](http://epsg.io/32126)) or NAD83 Oregon State "
            "Plane South ([EPSG:32127](http://epsg.io/32127))."
        ),
        "creator_contact": (
            "Jonathan Allan, DOGAMI, Jonathan.ALLAN@oregon.gov"
        ),
        # Surveys before this date came from airborne LIDAR; later ones from GPS.
        # None means every survey is a GPS ground survey.
        "lidar_before": date(2004, 1, 1),
        # NetCDF global attributes
        "netcdf_title": "DOGAMI-NANOOS Oregon Beach and Shoreline Mapping Analysis Program",
        "creator_name": "Jonathan Allan",
        "creator_type": "person",
        "creator_sector": "academic",
        "contributor_name": "Jonathan Allan, Seth Travis",
        "contributor_email": "Jonathan.ALLAN@oregon.gov, setht1@uw.edu",
        "contributor_role": "principalInvestigator, publisher",
        "contributor_url": "http://www.oregongeology.org/, https://www.nanoos.org/",
    },
    "WA-ECOLOGY": {
        "program_title": (
            "Washington State Department of Ecology - NANOOS Coastal Monitoring and "
            "Analysis Program (CMAP)"
        ),
        "organization_links": (
            "- Ecology: Washington State Department of Ecology, "
            "[https://ecology.wa.gov](https://ecology.wa.gov)"
        ),
        "region": "the southwest Washington coast",
        "methods": (
            "Easting, northing and surface elevation were measured at each survey point. "
            "Monitoring began in summer 1997 and is based on repeated high-accuracy ground "
            "surveys of selected beach profiles using Real-Time Kinematic Global Navigation "
            "Satellite System (RTK-GNSS) instruments mounted on either a backpack or an "
            "all-terrain vehicle (ATV)."
        ),
        "projection_intro": (
            "Spatial coordinates used in Washington State Department of Ecology Coastal "
            "Monitoring and Analysis Program datasets are encoded in NAD83 Washington State "
            "Plane South ([EPSG:32149](http://epsg.io/32149))."
        ),
        "creator_contact": (
            "Washington State Department of Ecology, Coastal Monitoring and Analysis Program"
        ),
        "lidar_before": None,
        "netcdf_title": (
            "Washington State Department of Ecology Coastal Monitoring and Analysis Program"
        ),
        "creator_name": "Washington State Department of Ecology",
        "creator_type": "institution",
        "creator_sector": "government",
        "contributor_name": "Seth Travis",
        "contributor_email": "setht1@uw.edu",
        "contributor_role": "publisher",
        "contributor_url": "https://www.nanoos.org/",
    },
}


def get_provider_profile(provider: str) -> dict[str, Any]:
    """Return the profile for a catalog 'provider' value, or raise a clear error."""
    try:
        return PROVIDER_PROFILES[provider]
    except KeyError:
        raise KeyError(
            f"No provider profile for '{provider}'. Add one to provider_profiles.py "
            f"(known providers: {', '.join(sorted(PROVIDER_PROFILES))})."
        ) from None


def measurement_approach(survey_date: Any, provider: str) -> str:
    """Return 'LIDAR' or 'GPS' for a survey date according to the provider's history."""
    lidar_before = get_provider_profile(provider)["lidar_before"]
    if lidar_before is not None and survey_date < type(survey_date)(lidar_before):
        return "LIDAR"
    return "GPS"
