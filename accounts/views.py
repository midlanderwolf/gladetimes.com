import secrets

from django.contrib.auth import get_user_model, login
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from sql_util.utils import SubqueryCount

from . import discord, forms

UserModel = get_user_model()


def discord_not_approved(request):
    if request.user.is_authenticated:
        return redirect("/")
    return render(request, "discord_not_approved.html")


def discord_login(request):
    state = secrets.token_urlsafe(32)
    request.session["discord_oauth_state"] = state
    redirect_uri = request.build_absolute_uri(reverse("discord_callback"))
    return redirect(discord.get_authorize_url(redirect_uri, state))


def discord_callback(request):
    state = request.GET.get("state")
    expected_state = request.session.pop("discord_oauth_state", None)
    code = request.GET.get("code")

    if not code or not state or not expected_state or state != expected_state:
        return redirect("discord_not_approved")

    redirect_uri = request.build_absolute_uri(reverse("discord_callback"))
    access_token = discord.exchange_code(code, redirect_uri)
    discord_user = discord.get_user(access_token)
    discord_id = discord_user["id"]
    discord_username = discord_user.get("global_name") or discord_user["username"]
    discord_email = discord_user.get("email") or ""

    user = UserModel.objects.filter(discord_id=discord_id).first()

    if user:
        if discord.is_approved(discord_id):
            login(request, user)
            return redirect("/")
        return redirect("discord_not_approved")

    request.session["discord_pending"] = {
        "discord_id": discord_id,
        "discord_username": discord_username,
        "discord_email": discord_email,
    }
    return redirect("discord_setup_username")


def discord_setup_username(request):
    pending = request.session.get("discord_pending")
    if not pending:
        return redirect("discord_not_approved")

    if request.method == "POST":
        form = forms.SetupUsernameForm(request.POST)
        if form.is_valid():
            discord_id = pending["discord_id"]
            fallback_email = f"discord-{discord_id}@users.invalid"
            email = pending.get("discord_email") or fallback_email
            try:
                user = UserModel.objects.create_user(
                    username=form.cleaned_data["username"],
                    email=email,
                    discord_id=discord_id,
                    discord_username=pending["discord_username"],
                )
            except IntegrityError:
                # email already belongs to another account - fall back to a
                # placeholder rather than fail the whole signup
                user = UserModel.objects.create_user(
                    username=form.cleaned_data["username"],
                    email=fallback_email,
                    discord_id=discord_id,
                    discord_username=pending["discord_username"],
                )
            del request.session["discord_pending"]
            if discord.is_approved(discord_id):
                login(request, user)
                return redirect("/")
            return redirect("discord_not_approved")
    else:
        form = forms.SetupUsernameForm(
            initial={"username": pending.get("discord_username", "")}
        )

    return render(request, "discord_setup_username.html", {"form": form})


def register(request):
    if request.method == "POST":
        form = forms.RegistrationForm(request.POST)
        if form.is_valid():
            form.save(request=request)
    else:
        form = None

        if (
            invite_code := request.GET.get("invite_code")
        ) and forms.invite_code_is_valid(invite_code):
            form = forms.RegistrationForm()
            form.fields["invite_code"].initial = invite_code

    return render(
        request,
        "register.html",
        {
            "form": form,
        },
    )


class RegisterConfirmView(auth_views.PasswordResetConfirmView):
    pass


class LoginView(auth_views.LoginView):
    form_class = forms.LoginForm


class PasswordResetView(auth_views.PasswordResetView):
    def get_context_data(self, *args, **kwargs):
        context_data = super().get_context_data(*args, **kwargs)
        context_data["form"].fields["email"].label = "Email address"
        return context_data


@login_required
def user_detail(request, pk):
    users = UserModel.objects.annotate(
        total_count=SubqueryCount("vehiclerevision"),
        approved_count=SubqueryCount(
            "vehiclerevision", filter=Q(disapproved=False, pending=False)
        ),
        disapproved_count=SubqueryCount(
            "vehiclerevision", filter=Q(pending=False, disapproved=True)
        ),
        pending_count=SubqueryCount(
            "vehiclerevision", filter=Q(pending=True, disapproved=False)
        ),
    )

    user = get_object_or_404(users, pk=pk)

    context = {"object": user}

    if request.user == user:
        form = forms.UserForm(request.POST or None, user=user)

        delete_form = forms.DeleteForm()

        if request.POST and form.is_valid():
            if "confirm_delete" in request.POST:
                delete_form = forms.DeleteForm(request.POST)
                if (
                    delete_form.is_valid()
                    and request.user == user
                    and delete_form.cleaned_data["confirm_delete"]
                ):
                    user.is_active = False
                    user.save(update_fields=["is_active"])

            elif "name" in form.changed_data:
                user.username = form.cleaned_data["name"]
                if not user.username:
                    user.username = user.email
                try:
                    user.save(update_fields=["username"])
                except IntegrityError:
                    form.add_error("name", "Username taken")
                    user.refresh_from_db()

        context["form"] = form
        context["delete_form"] = delete_form

    elif request.user.is_superuser:
        form = forms.UserPermissionsForm(request.POST or None, user=user)

        if request.POST and form.is_valid():
            user.user_permissions.set(form.cleaned_data["permissions"])

        context["form"] = form

    return render(request, "user_detail.html", context)
