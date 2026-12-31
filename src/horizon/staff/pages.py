"""The staff page: plain HTML forms on top of the same functions the command line uses."""

from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment as Templates
from jinja2 import FileSystemLoader, StrictUndefined
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from horizon.audit import Actor
from horizon.clock import Clock
from horizon.config import Environment
from horizon.engine import inventory
from horizon.engine.errors import EngineError, InvalidRequest
from horizon.localtime import EDMONTON
from horizon.models import Channel, ChannelProduct, Departure, StaffUser
from horizon.staff import accounts, queries
from horizon.worker import worker_problem

COOKIE = "__Host-horizon"  # The prefix makes browsers insist on HTTPS and on this exact site.
LARGEST_FORM = 10_000
HERE = Path(__file__).parent
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none';"
        " frame-ancestors 'none'"
    ),
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex",
}
# Shown after a change. A code in the address, so that nobody can craft a link with a
# message of their own.
DONE = {
    "seats": "The number of seats was changed.",
    "stopped": "Sales are stopped. Existing bookings are kept.",
    "opened": "The departure is on sale again.",
    "cancelled": "The tour is marked as cancelled, and its sales are stopped.",
    "restored": "The cancellation is undone. Sales are still stopped.",
    "paused": "The product is paused.",
    "resumed": "The product is on sale again.",
    "access": "The person's access was changed.",
}
TROUBLE = {
    "stopped": "The background work has stopped. Bookings work, but other sites are not told.",
    "late": "The background work is running late. Other sites may show old seat numbers.",
    "notifications refused": "GetYourGuide refused a message about our seats.",
}

Form = dict[str, str]


class LoginNeeded(HTTPException):
    def __init__(self) -> None:
        super().__init__(303, headers={"Location": "/staff/login"})


async def _form(request: Request) -> Form:
    """The fields of a form that was sent from our own page."""
    # Browsers always say where a form came from. This stops other sites from using a
    # logged-in person's browser to change something.
    origin = request.headers.get("origin", "").partition("://")[2]
    if not origin or origin != request.headers.get("host"):
        raise HTTPException(403, "This form was not sent from the staff page.")
    body = b""
    async for part in request.stream():
        body += part
        if len(body) > LARGEST_FORM:
            raise HTTPException(413, "The form is too large.")
    return dict(parse_qsl(body.decode(errors="replace"), keep_blank_values=True))


SentForm = Annotated[Form, Depends(_form)]


def _number(form: Form, name: str) -> int:
    value = form.get(name, "").strip()
    if not (value.isascii() and value.isdigit() and len(value) <= 6):
        raise InvalidRequest("Enter a whole number.")
    return int(value)


def _reason(form: Form) -> str:
    return form.get("reason", "").strip()[:500]


def create_staff_router(engine: Engine, environment: Environment, now: Clock) -> APIRouter:
    router = APIRouter(prefix="/staff", include_in_schema=False)
    limiter = accounts.LoginLimiter()
    templates = Templates(
        loader=FileSystemLoader(HERE / "templates"), autoescape=True, undefined=StrictUndefined
    )
    templates.filters["party"] = queries.party
    templates.filters["travelers"] = queries.travelers
    templates.filters["local"] = lambda at, zone=EDMONTON: at.astimezone(ZoneInfo(zone))
    style = (HERE / "style.css").read_text()

    def page(template: str, status: int = 200, /, **values: Any) -> HTMLResponse:
        values = {"user": None, "message": None, "problem": None, **values}
        html = templates.get_template(template).render(environment=environment.value, **values)
        return HTMLResponse(html, status, HEADERS)

    def person(request: Request) -> StaffUser:
        token = request.cookies.get(COOKIE)
        with Session(engine) as session:
            user = accounts.who_is(session, token, now) if token else None
        if user is None:
            raise LoginNeeded
        return user

    Viewer = Annotated[StaffUser, Depends(person)]

    def manager(user: Viewer) -> StaffUser:
        if user.role != "manager":
            raise HTTPException(403, "Only a manager can do this.")
        return user

    Manager = Annotated[StaffUser, Depends(manager)]

    def change(
        user: StaffUser, back: str, done: str, work: Callable[[Session, Actor], None]
    ) -> Response:
        """Do one change in one transaction, then show the page it belongs to."""
        try:
            with Session(engine) as session, session.begin():
                work(session, Actor(f"staff:{user.name}"))
        except EngineError as error:
            return page("problem.html", 409, user=user, problem=str(error), back=back)
        return RedirectResponse(f"{back}?done={done}", 303, HEADERS)

    # --- logging in ---

    @router.get("/style.css")
    def stylesheet() -> Response:
        return Response(style, media_type="text/css", headers={"Cache-Control": "max-age=300"})

    @router.get("/login")
    def login_page() -> Response:
        return page("login.html", name="")

    @router.post("/login")
    def login(form: SentForm) -> Response:
        name = form.get("name", "").strip().lower()[:50]
        if not limiter.allows(name):
            return page("login.html", 429, name=name, problem="Too many attempts. Wait 10 minutes.")
        with Session(engine) as session, session.begin():
            token = accounts.log_in(session, name, form.get("password", ""), now)
        if token is None:
            limiter.failed(name)
            return page("login.html", 401, name=name, problem="The name or password is wrong.")
        answer = RedirectResponse("/staff/", 303, HEADERS)
        answer.set_cookie(
            COOKIE,
            token,
            max_age=int(accounts.LOGIN_LASTS.total_seconds()),
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return answer

    @router.post("/logout")
    def logout(request: Request, _: SentForm) -> Response:
        with Session(engine) as session, session.begin():
            accounts.log_out(session, request.cookies.get(COOKIE, ""))
        answer = RedirectResponse("/staff/login", 303, HEADERS)
        answer.delete_cookie(COOKIE, secure=True, httponly=True, samesite="lax")
        return answer

    # --- departures ---

    @router.get("")
    @router.get("/")
    def day(user: Viewer, date: str = "", done: str = "") -> Response:
        today = now().astimezone(ZoneInfo(EDMONTON)).date()
        when = _date(date) or today
        with Session(engine) as session:
            return page(
                "day.html",
                user=user,
                message=DONE.get(done),
                today=today,
                when=when,
                before=when - timedelta(days=1),
                after=when + timedelta(days=1),
                runs=queries.day(session, when, now()),
                trouble=TROUBLE.get(worker_problem(session, now) or ""),
                unfinished=queries.cancelled_with_bookings(session, now()),
            )

    @router.get("/runs/{run_id}")
    def run(user: Viewer, run_id: int, done: str = "") -> Response:
        with Session(engine) as session:
            view = queries.run(session, run_id, now())
            if view is None:
                raise HTTPException(404, "There is no such trip.")
            return page(
                "run.html",
                user=user,
                message=DONE.get(done),
                view=view,
                history=queries.history(session, view),
            )

    @router.post("/runs/{run_id}/seats")
    def seats(user: Manager, run_id: int, form: SentForm) -> Response:
        def work(session: Session, actor: Actor) -> None:
            inventory.change_seats(
                session,
                run_id,
                set_to=_number(form, "seats"),
                actor=actor,
                reason=_reason(form),
                now=now,
            )

        return change(user, f"/staff/runs/{run_id}", "seats", work)

    def departure_change(user: StaffUser, departure_id: int, form: Form, done: str) -> Response:
        with Session(engine) as session:
            found = session.get(Departure, departure_id)
            if found is None:
                raise HTTPException(404, "There is no such departure.")
            run_id = found.run_id

        def work(session: Session, actor: Actor) -> None:
            departure = session.get_one(Departure, departure_id)
            action, value = {
                "stopped": (inventory.set_blocked, True),
                "opened": (inventory.set_blocked, False),
                "cancelled": (inventory.set_departure_cancelled, True),
                "restored": (inventory.set_departure_cancelled, False),
            }[done]
            action(session, departure, value, actor=actor, reason=_reason(form), now=now)

        return change(user, f"/staff/runs/{run_id}", done, work)

    @router.post("/departures/{departure_id}/stop")
    def stop(user: Manager, departure_id: int, form: SentForm) -> Response:
        return departure_change(user, departure_id, form, "stopped")

    @router.post("/departures/{departure_id}/open")
    def reopen(user: Manager, departure_id: int, form: SentForm) -> Response:
        return departure_change(user, departure_id, form, "opened")

    @router.post("/departures/{departure_id}/cancel")
    def cancel(user: Manager, departure_id: int, form: SentForm) -> Response:
        return departure_change(user, departure_id, form, "cancelled")

    @router.post("/departures/{departure_id}/restore")
    def restore(user: Manager, departure_id: int, form: SentForm) -> Response:
        return departure_change(user, departure_id, form, "restored")

    # --- bookings and products ---

    @router.get("/bookings")
    def bookings(user: Viewer, q: str = "") -> Response:
        words = q.strip()[:100]
        with Session(engine) as session:
            found = queries.search(session, words) if len(words) >= 2 else []
            return page(
                "bookings.html", user=user, words=words, found=found, most=queries.MOST_RESULTS
            )

    @router.get("/products")
    def products(user: Viewer, done: str = "") -> Response:
        with Session(engine) as session:
            rows = queries.listings(session)
            return page("products.html", user=user, message=DONE.get(done), rows=rows)

    def listing_change(user: StaffUser, listing_id: int, form: Form, active: bool) -> Response:
        def work(session: Session, actor: Actor) -> None:
            found = session.execute(
                select(Channel.code, ChannelProduct.external_id)
                .join(ChannelProduct, ChannelProduct.channel_id == Channel.id)
                .where(ChannelProduct.id == listing_id)
            ).first()
            if found is None:
                raise InvalidRequest("There is no such product.")
            inventory.set_listing_active(
                session, *found, active, actor=actor, reason=_reason(form), now=now
            )

        return change(user, "/staff/products", "resumed" if active else "paused", work)

    @router.post("/products/{listing_id}/pause")
    def pause(user: Manager, listing_id: int, form: SentForm) -> Response:
        return listing_change(user, listing_id, form, False)

    @router.post("/products/{listing_id}/resume")
    def resume(user: Manager, listing_id: int, form: SentForm) -> Response:
        return listing_change(user, listing_id, form, True)

    # --- people ---

    def people_page(user: StaffUser, status: int = 200, **values: Any) -> Response:
        with Session(engine) as session:
            people = session.scalars(
                select(StaffUser).order_by(StaffUser.active.desc(), StaffUser.name)
            ).all()
            values = {"created": None, **values}
            return page(
                "people.html", status, user=user, people=people, owner=accounts.OWNER, **values
            )

    @router.get("/people")
    def people(user: Manager, done: str = "") -> Response:
        return people_page(user, message=DONE.get(done))

    @router.post("/people")
    def add_person(user: Manager, form: SentForm) -> Response:
        name = form.get("name", "").strip().lower()
        try:
            with Session(engine) as session, session.begin():
                password = accounts.add_user(
                    session, name, form.get("role", ""), Actor(f"staff:{user.name}"), now
                )
        except EngineError as error:
            return people_page(user, 409, problem=str(error))
        return people_page(user, created=(name, password))

    @router.post("/people/{user_id}/password")
    def reset(user: Manager, user_id: int, _: SentForm) -> Response:
        try:
            with Session(engine) as session, session.begin():
                created = accounts.reset_password(
                    session, user_id, Actor(f"staff:{user.name}"), now
                )
        except EngineError as error:
            return people_page(user, 409, problem=str(error))
        return people_page(user, created=created)

    @router.post("/people/{user_id}/access")
    def access(user: Manager, user_id: int, form: SentForm) -> Response:
        wanted = form.get("access", "")

        def work(session: Session, actor: Actor) -> None:
            target = session.get(StaffUser, user_id)
            role = wanted if wanted != "none" else (target.role if target else "")
            accounts.set_access(
                session, user_id, role=role, active=wanted != "none", actor=actor, now=now
            )

        return change(user, "/staff/people", "access", work)

    @router.get("/password")
    def password_page(user: Viewer) -> Response:
        return page("password.html", user=user, owner=accounts.OWNER)

    @router.post("/password")
    def change_password(user: Viewer, form: SentForm) -> Response:
        try:
            if not limiter.allows(user.name):
                raise InvalidRequest("Too many attempts. Wait 10 minutes.")
            if form.get("new") != form.get("again"):
                raise InvalidRequest("The two new passwords are not the same.")
            with Session(engine) as session, session.begin():
                accounts.change_password(
                    session, user.name, form.get("old", ""), form.get("new", ""), now
                )
        except EngineError as error:
            limiter.failed(user.name)
            return page("password.html", 409, user=user, owner=accounts.OWNER, problem=str(error))
        return page("login.html", name=user.name, message="Password changed. Please log in again.")

    return router


def _date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None
