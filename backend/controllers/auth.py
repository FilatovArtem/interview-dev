import os
from typing import Annotated

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints

from services.accounts import SESSION_COOKIE, SESSION_LIFETIME, AccountService

router = APIRouter(prefix='/api/auth', tags=['auth'], route_class=DishkaRoute)


class Credentials(BaseModel):
    email: EmailStr
    password: Annotated[str, Field(min_length=1, max_length=128, repr=False)]


class Registration(Credentials):
    display_name: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=80, pattern=r'^[^\x00]+$'
        ),
    ]
    password: Annotated[str, Field(min_length=8, max_length=128, repr=False)]


class Account(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    email: str
    display_name: str


def _secure_cookie() -> bool:
    return os.getenv('SESSION_COOKIE_SECURE', '').lower() in {'1', 'true'}


def _set_session(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        httponly=True,
        secure=_secure_cookie(),
        samesite='lax',
    )


@router.post('/register', status_code=201)
async def register(
    payload: Registration,
    response: Response,
    accounts: FromDishka[AccountService],
) -> Account:
    user, token = await accounts.register(payload.email, payload.display_name, payload.password)
    _set_session(response, token)
    return Account.model_validate(user)


@router.post('/login')
async def login(
    payload: Credentials,
    request: Request,
    response: Response,
    accounts: FromDishka[AccountService],
) -> Account:
    user, token = await accounts.login(
        payload.email, payload.password, request.cookies.get(SESSION_COOKIE)
    )
    _set_session(response, token)
    return Account.model_validate(user)


@router.get('/me')
async def me(request: Request, accounts: FromDishka[AccountService]) -> Account:
    user = await accounts.current_user(request.cookies.get(SESSION_COOKIE))
    return Account.model_validate(user)


@router.post('/logout', status_code=204)
async def logout(request: Request, accounts: FromDishka[AccountService]) -> Response:
    await accounts.logout(request.cookies.get(SESSION_COOKIE))
    response = Response(status_code=204)
    response.delete_cookie(SESSION_COOKIE, httponly=True, secure=_secure_cookie(), samesite='lax')
    return response
