"""Add a shop:  python -m app.cli "My shop" --stripe --nowpayments"""
import argparse
import os
from getpass import getpass

from cryptography.fernet import Fernet

from .db import connect
from .main import create_project


def main():
    args = argparse.ArgumentParser(description="Add a shop to Kudiguard.")
    args.add_argument("name")
    args.add_argument("--stripe", action="store_true", help="ask for the Stripe webhook signing secret")
    args.add_argument("--nowpayments", action="store_true", help="ask for the NOWPayments IPN secret")
    a = args.parse_args()
    box = Fernet(os.environ["KUDIGUARD_KEY"])
    # Prompted, not passed as arguments, so secrets stay out of the shell history.
    stripe = getpass("Stripe webhook signing secret: ") if a.stripe else None
    now = getpass("NOWPayments IPN secret: ") if a.nowpayments else None
    with connect().begin() as db:
        project, key = create_project(db, box, a.name, stripe, now)
        print(f"\nAPI key (shown once): {key}")
        for provider, on in (("stripe", stripe), ("nowpayments", now)):
            if on:
                print(f"{provider} webhook: https://YOUR-DOMAIN/hooks/{project.id}/{provider}")


if __name__ == "__main__":
    main()
