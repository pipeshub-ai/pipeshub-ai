# Upgrading to 1.0: sign-in changes, and SAML as a licensed feature

PipesHub 1.0 removed **generic OAuth/OIDC** sign-in (the "OAuth" provider with your own authorization, token and user-info URLs). **Azure AD** sign-in is now part of **Microsoft** sign-in: it was the same sign-in under another name. Password, email OTP, Google and Microsoft sign-in stay.

**SAML single sign-on** was removed in 1.0 too, and is now offered again as a licensed feature: it works while the install's license key covers SSO (a key without a features list covers it too). Without such a key, SAML is not offered at sign-in or in **Workspace → Authentication**, a saved SAML setup is kept as it is and works again once a key that covers SSO is entered, and password and email OTP keep working. The same happens when the install has had more users than its license covers for over 14 days, even when its key covers SSO. SAML works again once the number of users is within what the license covers: remove enough users, or buy enough seats. Everything below about a key that does not cover SSO applies to that case too.

If your workspace never turned on SAML or OAuth, nothing changes for you.

## Before you upgrade

If your workspace uses OAuth, or uses SAML and you have no license key that covers SSO:

1. In **Workspace → Authentication**, turn on another method: password, email OTP, Google or Microsoft.
2. Set up email (SMTP) under **Workspace → Mail**, if it isn't set up yet. People who have only ever signed in through SAML or OAuth have no password; email OTP and "Forgot password" both send email.
3. Tell your users which method to use after the upgrade.

If you use SAML and have a license key that covers SSO, enter it under **Workspace → License** and keep SAML on.

## What the upgrade does by itself

When the server starts, it rewrites each workspace's sign-in policy once:

- OAuth is taken out of every sign-in step. A step left with no method is dropped.
- If the policy named OAuth and does not offer password sign-in anywhere, password sign-in is added to the first step, so nobody is left without a way in.
- Azure AD becomes Microsoft. If Microsoft sign-in was not set up, the Azure AD client ID and tenant are copied to it.

SAML is not taken out of the policy. While the license key does not cover SSO, sign-in reads the policy as if SAML were not in it, adding password sign-in where SAML was the only way in; nothing saved changes. An install that ran an earlier 1.0 release had SAML taken out of its policy by that release's rewrite: an admin turns it back on in **Workspace → Authentication** once a key covers SSO. The saved SAML settings were never deleted.

Your saved OAuth settings are not deleted; they are no longer used.

## After you upgrade

Admins see a notice on **Workspace → Authentication** that names the methods the 1.0 rewrite turned off and lists the people who have signed in but never set a password. Anyone on that list who doesn't sign in with SAML, Google, Microsoft or email OTP needs a password:

- **With email set up:** they use **Forgot password** on the sign-in page.
- **Without email:** whoever runs the server creates a single-use link that lets one person choose their password, and sends it to them:

  ```bash
  # Docker Compose
  docker compose exec pipeshub-ai sh -c 'cd /app/backend && node dist/scripts/set-password-link.js person@example.com'

  # Kubernetes (Helm): use the app Service, which selects only the app pods. Its name is the chart's fullname:
  # fullnameOverride when set; otherwise the release name when it contains the chart name (nameOverride, default
  # "pipeshub-ai"), else <release>-<that name>; cut to 63 characters, then a trailing "-" dropped. To read it from
  # the cluster:
  #   kubectl get deployment -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=main -o name
  kubectl exec svc/<release fullname> -c pipeshub-ai -- sh -c 'cd /app/backend && node dist/scripts/set-password-link.js person@example.com'
  # If your role may not read Services, use an app pod named by its labels instead of svc/…
  kubectl get pods -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=main -o name
  ```

  The link works once and expires after the same time as a "Forgot password" email (`PASSWORD_RESET_LINK_EXPIRY`). This is also how an admin who only ever used SAML, and has no license key that covers SSO, gets back in.

The notice goes away once everyone on the list has a password.

## Setting up SAML

With a license key that covers SSO, **Workspace → Authentication → SAML SSO** shows the two values to enter at your identity provider, and takes its metadata XML or its sign-on URL and certificate:

- **ACS URL:** `<your PipesHub address>/api/v1/saml/signIn/callback`.
- **SP entity ID (issuer and audience):** the `SAML_SP_ENTITY_ID` environment variable, or the frontend URL when it is unset. Assertions must name it as their audience.
- **Email attribute:** the assertion attribute that holds each person's email. Only that attribute is read; a sign-in whose assertion has no valid email there is refused.

SAML must be a one-step sign-in. Each assertion must be signed with the saved certificate and is accepted once, at most five minutes after the identity provider issued it. People sign in from the PipesHub sign-in page or the desktop app. The assertion must name the request it answers (Okta and Entra ID do). A sign-in started from the identity provider's app tile (IdP-initiated) is refused with `saml_error=idp_initiated_unavailable`, even when the whole SAML response is signed: such a response is not tied to the browser that receives it. Hide or remove the PipesHub tile in the identity provider, or tell people to start from the PipesHub sign-in page.

## API changes

- `POST /api/v1/userAccount/oauth/exchange`, and `GET`/`POST /api/v1/configurationManager/authConfig/oauth` and `.../authConfig/azureAd` with their `/internal/` variants, are gone and answer `404`.
- `POST /api/v1/userAccount/authenticate` refuses `oauth` and `azureAd` (use `microsoft` for Azure AD accounts), and `samlSso`, which signs in through `/api/v1/saml/signIn`.
- Saving a sign-in policy (`POST /api/v1/orgAuthConfig/updateAuthMethod`) that names `oauth` or `azureAd` answers `400`.
- With a license key that covers SSO, `/api/v1/saml/signIn`, `/api/v1/saml/signIn/callback`, `/api/v1/saml/exchange` and `/api/v1/saml/desktop/exchange`, and `GET`/`POST /api/v1/configurationManager/authConfig/sso`, serve SAML, and a policy that names `samlSso` is saved (in a policy of one step). Without one they answer `403`, and so does saving a policy that adds `samlSso`.
- `GET /api/v1/orgAuthConfig/authMethods` also returns `unavailableMethods`: the methods held back now, `samlSso` without a license key that covers SSO.
