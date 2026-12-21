# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2023-2024 Valory AG
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.
#
# ------------------------------------------------------------------------------
"""Reset password."""

from typing import TYPE_CHECKING

from operate.account.user import UserAccount
from operate.constants import OLD_OPERATE_PASSWORD_ENV_VAR, USER_JSON
from operate.quickstart.run_service import ask_confirm_password
from operate.quickstart.utils import ask_or_get_from_env, print_section, print_title

if TYPE_CHECKING:
    from operate.cli import OperateApp


def reset_password(operate: "OperateApp") -> None:
    """Reset password."""
    print_title("Reset your password")

    # check if agent was started before
    if not (operate._path / USER_JSON).exists():
        print("No previous agent setup found. Exiting.")
        return

    old_password = None
    while old_password is None:
        old_password = ask_or_get_from_env(
            "\nEnter local user account password [hidden input]: ",
            True,
            OLD_OPERATE_PASSWORD_ENV_VAR,
        )
        if operate.user_account.is_valid(password=old_password):
            break
        old_password = None
        print("Invalid password!")

    print_section("Update local user account")
    new_password = ask_confirm_password()
    print("Resetting password of user account...")
    UserAccount.new(
        password=old_password,
        path=operate._path / USER_JSON,
    ).update(
        old_password=old_password,
        new_password=new_password,
    )

    print('Resetting password of "ethereum" wallet...')
    operate.password = old_password
    operate.wallet_manager.update_password(new_password=new_password)
    broken = operate.keys_manager.update_password(new_password=new_password)
    if broken:
        print(
            "WARNING: the following agent keys could not be re-encrypted "
            "and remain unusable; the corresponding agents must be "
            f"re-created via the safe recovery flow: {', '.join(broken)}"
        )

    print_section("Password reset done!")
