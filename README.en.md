[Original guide](README.md)

# Zhizhi activity points

This Django application records participation points for the Zhizhi program. It provides an administrative workflow for maintaining the activity ledger.

## Getting started

Review [config](config/) and [requirements.txt](requirements.txt) before preparing a local environment. The application code lives in [ledger](ledger/). Run `python manage.py check` with local test settings before starting the service. Keep production data and account credentials separate.

## Local preview

Install the requirements, run `python manage.py migrate`, and create a sample invitation with `python manage.py setup_zhizhi --demo --invite student`. Start the preview with `python manage.py runserver 127.0.0.1:8000`. Use `python manage.py test` to check the ledger. Set `ZHIZHI_PUBLIC_HOST` and include it in `DJANGO_HOSTS` before generating external invitations. Set `ZHIZHI_OWNER_USERNAME`, `ZHIZHI_IDENTITY_SOCKET` and `ZHIZHI_OWNER_PASSWORD_URL` for an external owner account.
