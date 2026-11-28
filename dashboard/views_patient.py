"""Patient dashboard (/patient/*): doctor search, doctor profile with slot browser, booking,
own appointments with cancellation and rescheduling, waitlists with hold offers, refund history,
own profile."""

import uuid
from datetime import date, datetime, timedelta
from urllib.parse import quote

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import api_client, weblog
from .api_client import ApiError
from .security import role_required
from .views_auth import form_body

bp = Blueprint("patient", __name__, url_prefix="/patient")
PROFILE_FIELDS = ["first_name", "last_name", "date_of_birth", "gender", "phone", "address", "city",
                  "emergency_contact_name", "emergency_contact_phone"]
SEARCH_FILTERS = ("name", "hospital", "specialisation", "city")
APPOINTMENT_VIEWS = ("upcoming", "past")


@bp.get("/")
@role_required("patient")
def home():
    return redirect(url_for("patient.search"))


@bp.get("/search")
@role_required("patient")
def search():
    filters = {key: request.args.get(key, "").strip() for key in SEARCH_FILTERS}
    params = {key: value for key, value in filters.items() if value}
    page = request.args.get("page", "1")
    params["page"] = page if page.isdigit() and int(page) > 0 else "1"
    result = {"doctors": [], "page": 1, "has_more": False}
    try:
        result = api_client.call("GET", "/doctors", params=params)
    except ApiError as exc:
        flash(exc.message, "error")
    return render_template("patient/search.html", filters=filters, result=result)


@bp.get("/doctors/<doctor_id>")
@role_required("patient")
def doctor(doctor_id):
    profile = api_client.call("GET", f"/doctors/{doctor_id}")["doctor"]
    start = request.args.get("from") or date.today().isoformat()
    try:
        end = request.args.get("to") or (date.fromisoformat(start) + timedelta(days=6)).isoformat()
    except ValueError:
        start, end = date.today().isoformat(), (date.today() + timedelta(days=6)).isoformat()
    params = {"from": start, "to": end}
    if request.args.get("consultationTypeId"):
        params["consultationTypeId"] = request.args["consultationTypeId"]
    slots = {"slots": [], "timezone": profile.get("timezone")}
    try:
        slots = api_client.call("GET", f"/doctors/{doctor_id}/slots", params=params)
    except ApiError as exc:
        flash(exc.message, "error")
    by_day = {}
    for slot in slots["slots"]:
        by_day.setdefault(slot["local_start"][:10], []).append(slot)
    return render_template("patient/doctor.html", doctor=profile, slots_by_day=by_day, timezone=slots.get("timezone"),
                           params=params)


def _find_slot(slot_id):
    """The open slot behind a slot id (<doctorId>#<UTC start>), from the doctor's slot lookup."""
    doctor_id, _, start = slot_id.partition("#")
    try:
        start_day = datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ").date()
    except ValueError:
        return None, None
    # Slot lookup takes dates in the doctor's time zone; one day either side covers every offset.
    params = {"from": (start_day - timedelta(days=1)).isoformat(), "to": (start_day + timedelta(days=1)).isoformat()}
    result = api_client.call("GET", f"/doctors/{doctor_id}/slots", params=params)
    for slot in result.get("slots", []):
        if slot["slot_id"] == slot_id:
            return doctor_id, slot
    return doctor_id, None


@bp.get("/book")
@role_required("patient")
def book():
    slot_id = request.args.get("slot_id", "")
    doctor_id, slot = _find_slot(slot_id)
    if not doctor_id:
        flash("That slot could not be found.", "error")
        return redirect(url_for("patient.search"))
    if not slot or slot.get("free_seats", 0) <= 0:
        flash("That time is no longer available. Please choose another one.", "warning")
        return redirect(url_for("patient.doctor", doctor_id=doctor_id))
    patient_profile = api_client.call("GET", "/patients/me")["profile"]
    required_patient_fields = {
        "first_name": "first name", "last_name": "last name", "date_of_birth": "date of birth",
        "gender": "gender", "phone": "phone number", "address": "address", "city": "city",
        "emergency_contact_name": "emergency contact name",
        "emergency_contact_phone": "emergency contact phone",
    }
    missing = [label for field, label in required_patient_fields.items()
               if not str(patient_profile.get(field) or "").strip()]
    if missing:
        flash("Complete your patient profile before booking. Missing: " + ", ".join(missing), "warning")
        return redirect(url_for("patient.profile", next=url_for("patient.book", slot_id=slot_id)))
    profile = api_client.call("GET", f"/doctors/{doctor_id}")["doctor"]
    # One key per confirmation page: pressing the button twice books once.
    return render_template("patient/book.html", slot=slot, doctor=profile, idempotency_key=str(uuid.uuid4()))


@bp.post("/book")
@role_required("patient")
def book_confirm():
    slot_id = request.form.get("slot_id", "")
    doctor_id = slot_id.partition("#")[0]
    try:
        result = api_client.call("POST", "/appointments", {"slot_id": slot_id},
                                 headers={"Idempotency-Key": request.form.get("idempotency_key", "")})
    except ApiError as exc:
        weblog.warning("booking failed", slotId=slot_id, doctorId=doctor_id, apiStatus=exc.status,
                       apiError=exc.message)
        flash(exc.message, "error")
        if doctor_id:
            return redirect(url_for("patient.doctor", doctor_id=doctor_id))
        return redirect(url_for("patient.search"))
    appointment = result["appointment"]
    weblog.info("appointment booked", appointmentId=appointment["appointment_id"], slotId=slot_id, doctorId=doctor_id,
                consultationTypeId=appointment.get("consultation_type_id"), fee=appointment.get("consultation_fee"))
    flash(f"Booked: {appointment['consultation_type_name']} with Dr. {appointment['doctor']['first_name']} "
          f"{appointment['doctor']['last_name']}.", "success")
    return redirect(url_for("patient.appointments", highlight=appointment["appointment_id"]))


@bp.get("/appointments")
@role_required("patient")
def appointments():
    show = request.args.get("show", "upcoming")
    show = show if show in APPOINTMENT_VIEWS else "upcoming"
    items = []
    try:
        items = api_client.call("GET", "/appointments", params={"status": show})["appointments"]
    except ApiError as exc:
        flash(exc.message, "error")
    return render_template("patient/appointments.html", appointments=items, show=show,
                           highlight=request.args.get("highlight"))


@bp.post("/appointments/<appointment_id>/cancel")
@role_required("patient")
def cancel(appointment_id):
    try:
        result = api_client.call("DELETE", f"/appointments/{appointment_id}")
    except ApiError as exc:
        weblog.warning("cancel failed", appointmentId=appointment_id, apiStatus=exc.status, apiError=exc.message)
        flash(exc.message, "error")
        return redirect(url_for("patient.appointments"))
    refund = result.get("refund") or {}
    amount = float(refund.get("refund_amount") or 0)
    kept = float(refund.get("cancellation_fee_amount") or 0)
    weblog.info("appointment cancelled", appointmentId=appointment_id, tier=refund.get("tier"),
                refundPercent=refund.get("refund_percent"), refundAmount=amount, cancellationFee=kept)
    if amount:
        message = f"Appointment cancelled. You get ₹{amount:,.2f} back ({refund.get('refund_percent')}% of the fee)."
        if kept:
            message += f" ₹{kept:,.2f} is kept as a cancellation fee."
    else:
        message = (f"Appointment cancelled. There is no refund because it was too close to the appointment time, "
                   f"so the full ₹{kept:,.2f} is kept as a cancellation fee.")
    flash(message, "success")
    return redirect(url_for("patient.appointments"))


RESCHEDULE_DAYS = 14  # how far ahead the reschedule page looks for another slot


@bp.get("/appointments/<appointment_id>/reschedule")
@role_required("patient")
def reschedule(appointment_id):
    try:
        appointment = api_client.call("GET", f"/appointments/{appointment_id}")["appointment"]
    except ApiError as exc:
        flash(exc.message, "error")
        return redirect(url_for("patient.appointments"))
    if appointment["status"] != "CONFIRMED":
        flash("Only a confirmed appointment can be rescheduled.", "warning")
        return redirect(url_for("patient.appointments"))
    today = date.today()
    params = {"from": today.isoformat(), "to": (today + timedelta(days=RESCHEDULE_DAYS)).isoformat(),
              "consultationTypeId": appointment["consultation_type_id"]}
    options = []
    try:
        found = api_client.call("GET", f"/doctors/{appointment['doctor']['doctor_id']}/slots", params=params)
        options = [slot for slot in found["slots"]
                   if slot.get("free_seats", 0) > 0 and slot["slot_id"] != appointment["slot_id"]]
    except ApiError as exc:
        flash(exc.message, "error")
    by_day = {}
    for slot in options:
        by_day.setdefault(slot["local_start"][:10], []).append(slot)
    return render_template("patient/reschedule.html", appointment=appointment, slots_by_day=by_day)


@bp.post("/appointments/<appointment_id>/reschedule")
@role_required("patient")
def reschedule_confirm(appointment_id):
    slot_id = request.form.get("slot_id", "")
    try:
        result = api_client.call("PATCH", f"/appointments/{appointment_id}", {"slot_id": slot_id})
    except ApiError as exc:
        weblog.warning("reschedule failed", appointmentId=appointment_id, slotId=slot_id, apiStatus=exc.status,
                       apiError=exc.message)
        flash(exc.message, "error")
        return redirect(url_for("patient.reschedule", appointment_id=appointment_id))
    if result.get("status") == "IN_PROGRESS":
        weblog.info("reschedule in progress", appointmentId=appointment_id, slotId=slot_id)
        flash(result.get("message") or "Your reschedule is being processed.", "warning")
        return redirect(url_for("patient.appointments"))
    moved = result["appointment"]
    weblog.info("appointment rescheduled", appointmentId=appointment_id, slotId=moved.get("slot_id"),
                rescheduleCount=moved.get("reschedule_count"))
    flash("Rescheduled. Your appointment is now on the new time.", "success")
    return redirect(url_for("patient.appointments", highlight=appointment_id))


@bp.get("/waitlists")
@role_required("patient")
def waitlists():
    data = {"waitlists": [], "max_waitlists": None}
    try:
        data = api_client.call("GET", "/patients/me/waitlists")
    except ApiError as exc:
        flash(exc.message, "error")
    return render_template("patient/waitlists.html", data=data)


@bp.post("/waitlist/join")
@role_required("patient")
def waitlist_join():
    slot_id = request.form.get("slot_id", "")
    doctor_id = slot_id.partition("#")[0]
    try:
        result = api_client.call("POST", f"/slots/{quote(slot_id, safe='')}/waitlist")
    except ApiError as exc:
        weblog.warning("waitlist join failed", slotId=slot_id, apiStatus=exc.status, apiError=exc.message)
        flash(exc.message, "error")
        return redirect(url_for("patient.doctor", doctor_id=doctor_id) if doctor_id else url_for("patient.search"))
    place = (result.get("waitlist") or {}).get("position")
    weblog.info("waitlist joined", slotId=slot_id, position=place)
    where = f" (place {place})" if place else ""
    flash(f"You are on the waitlist{where}. If a seat opens, it is held for you for a short time to accept.", "success")
    return redirect(url_for("patient.waitlists"))


@bp.post("/waitlist/leave")
@role_required("patient")
def waitlist_leave():
    slot_id = request.form.get("slot_id", "")
    try:
        api_client.call("DELETE", f"/slots/{quote(slot_id, safe='')}/waitlist")
    except ApiError as exc:
        weblog.warning("waitlist leave failed", slotId=slot_id, apiStatus=exc.status, apiError=exc.message)
        flash(exc.message, "error")
    else:
        weblog.info("waitlist left", slotId=slot_id)
        flash("You left the waitlist.", "success")
    return redirect(url_for("patient.waitlists"))


@bp.post("/waitlist/offers/<offer_id>/accept")
@role_required("patient")
def waitlist_accept(offer_id):
    try:
        patient_profile = api_client.call("GET", "/patients/me")["profile"]
        required = ("first_name", "last_name", "date_of_birth", "gender", "phone", "address", "city",
                    "emergency_contact_name", "emergency_contact_phone")
        missing = [field.replace("_", " ") for field in required
                   if not str(patient_profile.get(field) or "").strip()]
        if missing:
            flash("Complete your patient profile before accepting a seat. Missing: " + ", ".join(missing), "warning")
            return redirect(url_for("patient.profile"))
        result = api_client.call("POST", f"/waitlist-offers/{offer_id}/accept")
    except ApiError as exc:
        weblog.warning("offer accept failed", offerId=offer_id, apiStatus=exc.status, apiError=exc.message)
        flash(exc.message, "error")
        return redirect(url_for("patient.waitlists"))
    appointment = result["appointment"]
    weblog.info("hold offer accepted", offerId=offer_id, appointmentId=appointment["appointment_id"])
    flash("The seat is yours. Your appointment is confirmed.", "success")
    return redirect(url_for("patient.appointments", highlight=appointment["appointment_id"]))


@bp.get("/refunds")
@role_required("patient")
def refunds():
    page = request.args.get("page", "1")
    page = page if page.isdigit() and int(page) > 0 else "1"
    data = {"refunds": [], "page": 1, "has_more": False, "totals": {}}
    try:
        data = api_client.call("GET", "/patients/me/refunds", params={"page": page})
    except ApiError as exc:
        flash(exc.message, "error")
    return render_template("patient/refunds.html", data=data)


@bp.route("/profile", methods=["GET", "POST"])
@role_required("patient")
def profile():
    if request.method == "POST":
        try:
            api_client.call("PUT", "/patients/me", form_body(PROFILE_FIELDS))
            flash("Profile saved", "success")
            next_url = request.args.get("next", "")
            if next_url.startswith("/") and not next_url.startswith("//"):
                return redirect(next_url)
            return redirect(url_for("patient.profile"))
        except ApiError as exc:
            flash(exc.message, "error")
    data = api_client.call("GET", "/patients/me")
    return render_template("patient/profile.html", profile=data["profile"])


@bp.post("/profile/delete")
@role_required("patient")
def delete_account():
    try:
        result = api_client.call("DELETE", "/patients/me")
    except ApiError as exc:
        flash(exc.message, "error")
        return redirect(url_for("patient.profile"))
    api_client.logout()
    flash(result.get("message", "Account removed"), "success")
    return redirect(url_for("auth.landing"))
