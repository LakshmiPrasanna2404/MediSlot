"""Doctor and patient profile helpers shared by auth, doctor and patient Lambdas."""

from . import config
from .http import APIError
from .validation import integer, text, timezone_name

DOCTOR_PROFILE_SQL = """
    SELECT d.doctor_id, d.user_id, u.first_name, u.last_name, u.email, u.is_active,
           d.licence_number, d.years_experience, d.qualifications, d.languages,
           d.timezone, d.profile_photo_s3_key,
           d.specialisation_id, s.name AS specialisation,
           d.hospital_id, h.name AS hospital_name, h.address AS hospital_address,
           h.city AS hospital_city,
           d.created_at, d.updated_at
    FROM doctors d
    JOIN users u ON u.user_id = d.user_id
    LEFT JOIN specialisations s ON s.specialisation_id = d.specialisation_id
    LEFT JOIN hospitals h ON h.hospital_id = d.hospital_id
"""

NAME_FIELDS = ("first_name", "last_name")

# A doctor's slots open for booking only once all of these are filled in.
# Registration may leave them empty; a profile update may not clear them.
SLOT_PROFILE_FIELDS = {
    "specialisation": "specialisation",
    "years_experience": "years of experience",
    "qualifications": "qualifications",
    "languages": "languages spoken",
    "hospital_name": "hospital name",
    "hospital_city": "hospital city",
    "hospital_address": "hospital address",
}


def name_values(body, required):
    """Validate first_name and last_name (each 1-60 characters) into users columns.

    Registration needs both (required=True); a profile update may send either.
    """
    values = {}
    for field in NAME_FIELDS:
        if required or field in body:
            values[field] = text(body.get(field), field, 60, required=True)
    return values


def display_name(row):
    """'First Last' for logs and messages; never stored."""
    return " ".join(part for part in (row.get("first_name"), row.get("last_name")) if part)


PATIENT_PROFILE_SQL = """
    SELECT p.patient_id, p.user_id, u.first_name, u.last_name, u.email, u.is_active,
           p.date_of_birth, p.gender, p.phone, p.address, p.city,
           p.emergency_contact_name, p.emergency_contact_phone,
           p.created_at, p.updated_at
    FROM patients p
    JOIN users u ON u.user_id = p.user_id
"""

PATIENT_FIELDS = {
    "date_of_birth": None,
    "gender": 10,
    "phone": 20,
    "address": 255,
    "city": 100,
    "emergency_contact_name": 100,
    "emergency_contact_phone": 20,
}

GENDERS = {"female", "male", "other", "undisclosed"}


def resolve_specialisation(cursor, value):
    """Map a specialisation name (or numeric id) from the seeded catalogue to its id."""
    if value in (None, ""):
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        cursor.execute("SELECT specialisation_id FROM specialisations WHERE specialisation_id = %s", (value,))
    else:
        name = text(value, "specialisation", 100, required=True)
        cursor.execute("SELECT specialisation_id FROM specialisations WHERE name = %s", (name,))
    row = cursor.fetchone()
    if row:
        return row["specialisation_id"]
    cursor.execute("SELECT name FROM specialisations ORDER BY name")
    raise APIError(400, "Unknown specialisation", {"allowed": [r["name"] for r in cursor.fetchall()]})


def find_or_create_hospital(cursor, name, address, city):
    """Return hospital_id for (name, city), creating the hospital if it is new.

    UNIQUE(name, city) makes this safe under concurrency: a racing insert
    lands on the same row through ON DUPLICATE KEY UPDATE.
    """
    name = text(name, "hospital_name", 200, required=True)
    city = text(city, "hospital_city", 100, required=True)
    address = text(address, "hospital_address", 255)
    cursor.execute(
        """
        INSERT INTO hospitals (name, address, city) VALUES (%s, %s, %s) AS new
        ON DUPLICATE KEY UPDATE
            hospital_id = LAST_INSERT_ID(hospitals.hospital_id),
            address = COALESCE(new.address, hospitals.address)
        """,
        (name, address, city),
    )
    return cursor.lastrowid


def doctor_values(cursor, body, creating):
    """Validate doctor profile fields and turn them into doctors-table columns.

    At registration (creating=True) every detail is optional. On an update a
    field that is sent must have a value, because the SLOT_PROFILE_FIELDS
    cannot be cleared once set, and a hospital needs its name, city and address.
    """
    required = not creating
    values = {}
    if "years_experience" in body:
        values["years_experience"] = integer(body["years_experience"], "years_experience", 0, 80, required=required)
    if "qualifications" in body:
        values["qualifications"] = text(body["qualifications"], "qualifications", 255, required=required)
    if "languages" in body:
        values["languages"] = text(body["languages"], "languages", 100, required=required)
    if "timezone" in body:
        values["timezone"] = timezone_name(body["timezone"])
    elif creating:
        values["timezone"] = config.config_value("doctors/default-timezone")
    if "specialisation" in body:
        if required and body["specialisation"] in (None, ""):
            raise APIError(400, "specialisation is required")
        values["specialisation_id"] = resolve_specialisation(cursor, body["specialisation"])
    hospital_keys = {"hospital_name", "hospital_address", "hospital_city"}
    if hospital_keys & set(body):
        if not body.get("hospital_name"):
            raise APIError(400, "hospital_name is required when setting a hospital")
        if required:
            for key in ("hospital_city", "hospital_address"):
                text(body.get(key), key, 255, required=True)
        values["hospital_id"] = find_or_create_hospital(
            cursor, body.get("hospital_name"), body.get("hospital_address"), body.get("hospital_city")
        )
    return values


def missing_profile_fields(row):
    """The SLOT_PROFILE_FIELDS still empty in a DOCTOR_PROFILE_SQL row, in form order."""
    present = {
        "specialisation": row["specialisation_id"],
        "years_experience": row["years_experience"],
        "qualifications": row["qualifications"],
        "languages": row["languages"],
        "hospital_name": row["hospital_name"],
        "hospital_city": row["hospital_city"],
        "hospital_address": row["hospital_address"],
    }
    return [field for field, value in present.items() if value is None or (isinstance(value, str) and not value.strip())]


def require_complete_profile(row):
    """409 unless the doctor has filled in every detail that opens their slots."""
    missing = missing_profile_fields(row)
    if missing:
        raise APIError(
            409,
            "Complete your profile before adding weekly hours. Missing: "
            + ", ".join(SLOT_PROFILE_FIELDS[field] for field in missing),
            {"missing_profile_fields": missing},
        )


PATIENT_REQUIRED_FIELDS = {
    "date_of_birth": "date of birth",
    "gender": "gender",
    "phone": "phone number",
    "address": "address",
    "city": "city",
    "emergency_contact_name": "emergency contact name",
    "emergency_contact_phone": "emergency contact phone",
}


def missing_patient_profile_fields(row):
    """Return patient details required before an appointment can be booked."""
    values = {
        "first_name": row.get("first_name"),
        "last_name": row.get("last_name"),
        **{field: row.get(field) for field in PATIENT_REQUIRED_FIELDS},
    }
    labels = {"first_name": "first name", "last_name": "last name", **PATIENT_REQUIRED_FIELDS}
    return [labels[field] for field, value in values.items()
            if value is None or (isinstance(value, str) and not value.strip())]


def require_complete_patient_profile(row):
    """Reject appointment creation until all patient contact details are present."""
    missing = missing_patient_profile_fields(row)
    if missing:
        raise APIError(409, "Complete your patient profile before booking. Missing: " + ", ".join(missing),
                       {"missing_profile_fields": missing})


def patient_values(body):
    """Validate patient profile fields (names match the patients table)."""
    from .validation import iso_date  # local import keeps module load light

    values = {}
    for field, max_length in PATIENT_FIELDS.items():
        if field not in body:
            continue
        if field == "date_of_birth":
            values[field] = iso_date(body[field], field, required=False)
        elif field == "gender":
            gender = text(body[field], field, 10)
            if gender is not None and gender.lower() not in GENDERS:
                raise APIError(400, "gender must be one of " + ", ".join(sorted(GENDERS)))
            values[field] = gender.lower() if gender else None
        else:
            values[field] = text(body[field], field, max_length)
    return values


def doctor_by_user(cursor, user_id):
    cursor.execute(DOCTOR_PROFILE_SQL + " WHERE d.user_id = %s", (user_id,))
    return cursor.fetchone()


def doctor_by_id(cursor, doctor_id):
    cursor.execute(DOCTOR_PROFILE_SQL + " WHERE d.doctor_id = %s", (doctor_id,))
    return cursor.fetchone()


def patient_by_user(cursor, user_id):
    cursor.execute(PATIENT_PROFILE_SQL + " WHERE p.user_id = %s", (user_id,))
    return cursor.fetchone()


def require_doctor(cursor, user_id):
    row = doctor_by_user(cursor, user_id)
    if not row or not row["is_active"]:
        raise APIError(404, "Doctor profile not found")
    return row


def require_patient(cursor, user_id):
    row = patient_by_user(cursor, user_id)
    if not row or not row["is_active"]:
        raise APIError(404, "Patient profile not found")
    return row
