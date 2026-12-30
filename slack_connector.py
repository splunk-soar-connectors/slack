# File: slack_connector.py
#
# Copyright (c) 2016-2026 Splunk Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software distributed under
# the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND,
# either express or implied. See the License for the specific language governing permissions
# and limitations under the License.
import fcntl
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from os.path import exists
from pathlib import Path
from urllib.parse import quote, unquote

import encryption_helper
import phantom.app as phantom
import phantom.rules as ph_rules
import requests
import sh
from bs4 import BeautifulSoup, UnicodeDammit
from django.http import HttpResponse
from phantom.base_connector import APPS_STATE_PATH

import slack_consts as consts


class RetVal(tuple):
    def __new__(cls, val1, val2=None):
        return tuple.__new__(RetVal, (val1, val2))


def _load_app_state(asset_id, app_connector=None):
    """This function is used to load the current state file.

    :param asset_id: asset_id
    :param app_connector: Object of app_connector class
    :return: state: Current state file as a dictionary
    """

    asset_id = str(asset_id)
    if not asset_id or not asset_id.isalnum():
        if app_connector:
            app_connector.debug_print("In _load_app_state: Invalid asset_id")
        return {}

    app_dir = os.path.dirname(os.path.abspath(__file__))
    state_file = f"{app_dir}/{asset_id}_state.json"
    real_state_file_path = os.path.realpath(state_file)
    if not os.path.dirname(real_state_file_path) == app_dir:
        if app_connector:
            app_connector.debug_print("In _load_app_state: Invalid asset_id")
        return {}

    state = {}
    try:
        with open(real_state_file_path) as state_file_obj:
            state_file_data = state_file_obj.read()
            state = json.loads(state_file_data)
    except Exception as e:
        if app_connector:
            app_connector.debug_print(f"In _load_app_state: Exception: {e!s}")

    if app_connector:
        app_connector.debug_print("Loaded state: ", state)

    return state


def _save_app_state(state, asset_id, app_connector=None):
    """This function is used to save current state in file.

    :param state: Dictionary which contains data to write in state file
    :param asset_id: asset_id
    :param app_connector: Object of app_connector class
    :return: status: phantom.APP_SUCCESS
    """

    asset_id = str(asset_id)
    if not asset_id or not asset_id.isalnum():
        if app_connector:
            app_connector.debug_print("In _save_app_state: Invalid asset_id")
        return {}

    app_dir = os.path.split(__file__)[0]
    state_file = f"{app_dir}/{asset_id}_state.json"

    real_state_file_path = os.path.realpath(state_file)
    if os.path.dirname(real_state_file_path) != app_dir:
        if app_connector:
            app_connector.debug_print("In _save_app_state: Invalid asset_id")
        return {}

    if app_connector:
        app_connector.debug_print("Saving state: ", state)

    try:
        with open(real_state_file_path, "w+") as state_file_obj:
            state_file_obj.write(json.dumps(state))
    except Exception as e:
        if app_connector:
            app_connector.debug_print(f"Unable to save state file: {e!s}")

    return phantom.APP_SUCCESS


def _derive_fallback_from_blocks(block_list):
    """Pull a short notification/accessibility fallback string from the first section/header block."""
    for b in block_list or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") in ("section", "header"):
            text = b.get("text")
            if isinstance(text, dict) and isinstance(text.get("text"), str):
                return text["text"]
    return ""


def _is_safe_path(basedir, path, follow_symlinks=True):
    """
    This function checks the given file path against the actual app directory
    path to combat path traversal attacks
    """
    if follow_symlinks:
        matchpath = os.path.realpath(path)
    else:
        matchpath = os.path.abspath(path)
    return basedir == os.path.commonpath((basedir, matchpath))


@contextmanager
def _question_file_lock(state_dir, qid):
    """Serialize answer writes and question expiration for one question ID."""
    lock_path = f"{state_dir}/{qid}.lock"
    if not _is_safe_path(state_dir, lock_path):
        raise ValueError("Invalid question lock path")
    with open(lock_path, "a+") as lock_file:  # nosemgrep
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _find_slack_bot_process(ps_output, asset_id, expected_pid=None):
    """Return the PID and command line for this asset's Slack bot process."""
    asset_id = str(asset_id)
    expected_pid = str(expected_pid) if expected_pid is not None else None
    for line in str(ps_output).splitlines():
        try:
            tokens = shlex.split(line)
        except ValueError:
            continue
        if len(tokens) < 2 or asset_id not in tokens:
            continue
        if not any(os.path.basename(token) == "slack_bot.py" for token in tokens):
            continue
        if expected_pid is not None:
            if expected_pid not in tokens[:2]:
                continue
            return expected_pid, line
        if tokens[1].isdigit():
            return tokens[1], line
    return None, None


def process_payload(payload, answer_path):
    if not exists(answer_path):
        final_payload = {"payloads": [payload], "replies_from": [payload.get("user").get("id")]}
        return final_payload
    else:
        old_payload = dict()
        try:
            with open(answer_path) as read_old_file:
                old_payload = json.loads(read_old_file.read())
        except Exception as e:
            return HttpResponse(
                f"Error while reading data from file: {e}", content_type="text/plain", status=400
            )
        current_user_id = payload.get("user").get("id")
        if current_user_id not in old_payload.get("replies_from"):
            old_payload["payloads"].append(payload)
            old_payload["replies_from"].append(payload.get("user").get("id"))
        else:
            user_payloads = old_payload.get("payloads")
            for data in user_payloads:
                if data.get("user").get("id") == current_user_id:
                    data["actions"] = payload.get("actions")

        return old_payload


def _validate_answer_payload(payload, question_path, permitted_users=None):
    """Validate a Slack interaction against the pending question metadata."""
    try:
        with open(question_path) as question_file:  # nosemgrep
            question = json.loads(question_file.read())
    except Exception:
        return False, "No pending question was found for this question ID"

    if not isinstance(payload, dict) or not isinstance(question, dict):
        return False, "The question response payload is invalid"

    if question.get("expired"):
        return False, "This question has expired"

    stored_choices = question.get("choices")
    if not isinstance(stored_choices, list):
        return False, "The pending question metadata is invalid"
    choices = {choice for choice in stored_choices if isinstance(choice, str)}
    actions = payload.get("actions")
    if not isinstance(actions, list) or not actions:
        return False, "The question response contains no answer"
    # Legacy interactive_message encodes the answer in `value`; modern block_actions encodes it
    # in `action_id`. Pick the field that matches the payload type.
    answer_field = "action_id" if payload.get("type") == "block_actions" else "value"
    if any(
        not isinstance(action, dict) or action.get(answer_field) not in choices
        for action in actions
    ):
        return False, "The answer is not one of the offered choices"

    channel = payload.get("channel")
    channel_id = channel.get("id") if isinstance(channel, dict) else None
    if question.get("channel") and channel_id != question["channel"]:
        return False, "The response came from a different Slack conversation"

    user = payload.get("user")
    user_id = user.get("id") if isinstance(user, dict) else None
    if not user_id:
        return False, "The question response does not identify a Slack user"
    if question.get("user") and user_id != question["user"]:
        return False, "The response did not come from the intended Slack user"

    if permitted_users:
        allowed_users = {
            value.strip() for value in str(permitted_users).split(",") if value.strip()
        }
        if user_id not in allowed_users:
            return False, consts.SLACK_ERROR_RESPONDER_NOT_PERMITTED

    return True, None


def handle_request(request, path):
    app_file_name = request.path.split("/")[3]
    app_id = app_file_name.split("_")[-1]

    try:
        payload = request.POST.get("payload")
        payload = json.loads(payload)
        state_dir = f"{APPS_STATE_PATH}/{app_id}"

        if not payload:
            return HttpResponse(
                consts.SLACK_ERROR_PAYLOAD_NOT_FOUND, content_type="text/plain", status=400
            )

        # Modern Block Kit buttons posted by ask_question_channel_with_blocks come in as
        # `block_actions` with no callback_id. The action tags its actions block at post time
        # with `block_id = soar_qid:<qid>:<asset_id>` (plus a suffix for extra rows)
        # so we can correlate the click back to the pending question.
        if payload.get("type") == "block_actions":
            actions = payload.get("actions") or []
            if not actions or not isinstance(actions[0], dict):
                return HttpResponse(
                    "No action in block_actions payload", content_type="text/plain", status=400
                )
            block_id = actions[0].get("block_id") or ""
            if not block_id.startswith("soar_qid:"):
                # Not one of ours — ack with 200 so Slack doesn't surface a warning icon
                return HttpResponse("", content_type="text/plain", status=200)
            block_id_parts = block_id.split(":")
            if len(block_id_parts) not in (3, 4):
                return HttpResponse(
                    "Malformed soar_qid block_id", content_type="text/plain", status=400
                )
            _, qid, asset_id = block_id_parts[:3]
            callback_json = {}
        else:
            callback_id = payload.get("callback_id")
            if not callback_id:
                return HttpResponse(
                    consts.SLACK_ERROR_CALLBACK_ID_NOT_FOUND, content_type="text/plain", status=400
                )
            try:
                callback_json = json.loads(UnicodeDammit(callback_id).unicode_markup)
            except Exception as e:
                return HttpResponse(
                    consts.SLACK_ERROR_PARSE_JSON_FROM_CALLBACK_ID.format(error=e),
                    content_type="text/plain",
                    status=400,
                )
            asset_id = callback_json.get("asset_id")
            qid = callback_json.get("qid")

        try:
            int(asset_id)
        except (TypeError, ValueError):
            return HttpResponse(
                consts.SLACK_ERROR_STATE_FILE_NOT_FOUND, content_type="text/plain", status=400
            )

        state_filename = f"{asset_id}_state.json"
        state_dir = f"{APPS_STATE_PATH}/{app_id}"
        state_path = f"{state_dir}/{state_filename}"

        try:
            with open(state_path) as state_file_obj:  # nosemgrep
                state_file_data = state_file_obj.read()
                state = json.loads(state_file_data)
        except Exception as e:
            return HttpResponse(
                consts.SLACK_ERROR_UNABLE_TO_READ_STATE_FILE.format(error=e),
                content_type="text/plain",
                status=400,
            )

        my_token = state.get("token")
        if my_token:
            try:
                my_token = encryption_helper.decrypt(my_token, asset_id)
            except Exception:
                return RetVal(phantom.APP_ERROR, consts.SLACK_DECRYPTION_ERROR)

        their_token = payload.get("token")

        if not my_token or not their_token or my_token != their_token:
            return HttpResponse(
                consts.SLACK_ERROR_AUTH_FAILED, content_type="text/plain", status=400
            )

        if not qid:
            return HttpResponse(
                consts.SLACK_ERROR_ANSWER_FILE_NOT_FOUND, content_type="text/plain", status=400
            )

        answer_filename = f"{qid}.json"
        answer_path = f"{state_dir}/{answer_filename}"
        if not _is_safe_path(state_dir, answer_path):
            return HttpResponse(
                consts.SLACK_ERROR_INVALID_FILE_PATH, content_type="text/plain", status=400
            )

        question_path = f"{state_dir}/{qid}_question.json"
        if not _is_safe_path(state_dir, question_path):
            return HttpResponse(
                consts.SLACK_ERROR_INVALID_FILE_PATH, content_type="text/plain", status=400
            )

        with _question_file_lock(state_dir, qid):
            is_valid, validation_error = _validate_answer_payload(
                payload, question_path, state.get(consts.SLACK_JSON_PERMITTED_USERS)
            )
            if not is_valid:
                return HttpResponse(validation_error, content_type="text/plain", status=400)

            final_payload = process_payload(payload, answer_path)

            try:
                with open(answer_path, "w") as answer_file:  # nosemgrep
                    answer_file.write(json.dumps(final_payload))
            except Exception as e:
                return HttpResponse(
                    consts.SLACK_ERROR_WHILE_WRITING_ANSWER_FILE.format(error=e),
                    content_type="text/plain",
                    status=400,
                )

        if payload.get("type") == "block_actions":
            # Silent ack — the caller's buttons handle their own post-click UX via the Block Kit
            # pre-click `confirm` dialog, and the message is deliberately not replaced.
            return HttpResponse("", content_type="text/plain", status=200)

        confirmation = callback_json.get("confirmation", "Received response")
        return HttpResponse(f"Response: {confirmation}", content_type="text/plain", status=200)

    except Exception as e:
        return HttpResponse(
            consts.SLACK_ERROR_PROCESS_RESPONSE.format(error=e),
            content_type="text/plain",
            status=500,
        )


# Define the App Class
class SlackConnector(phantom.BaseConnector):
    def __init__(self):
        # Call the BaseConnectors init first
        super().__init__()

        self._base_url = None
        self._state = {}
        self._slack_client = None
        self._interval = None
        self._timeout = None
        self._socket_token = None
        self._verification_token = None
        self._permit_act = None
        self._permit_playbook = None
        self._permit_container = None
        self._permit_list = None
        self._permitted_users = None

    def encrypt_state(self, encrypt_var, token_name):
        """Handle encryption of token.
        :param encrypt_var: Variable needs to be encrypted
        :return: encrypted variable
        """
        self.debug_print(consts.SLACK_ENCRYPT_TOKEN.format(token_name))  # nosemgrep
        return encryption_helper.encrypt(encrypt_var, self.get_asset_id())

    def decrypt_state(self, decrypt_var, token_name):
        """Handle decryption of token.
        :param decrypt_var: Variable needs to be decrypted
        :return: decrypted variable
        """
        self.debug_print(consts.SLACK_DECRYPT_TOKEN.format(token_name))  # nosemgrep
        return encryption_helper.decrypt(decrypt_var, self.get_asset_id())

    def initialize(self):
        config = self.get_config()
        self._state = self.load_state()

        if not isinstance(self._state, dict):
            self.debug_print("Resetting the state file with the default format")
            self._state = {"app_version": self.get_app_json().get("app_version")}

        self._bot_token = config.get(consts.SLACK_JSON_BOT_TOKEN)
        self._socket_token = config.get(consts.SLACK_JSON_SOCKET_TOKEN)
        self._ph_auth_token = config.get(consts.SLACK_JSON_PH_AUTH_TOKEN)
        self._permit_act = config.get(consts.SLACK_JSON_PERMIT_BOT_ACT, False)
        self._permit_playbook = config.get(consts.SLACK_JSON_PERMIT_BOT_PLAYBOOK, False)
        self._permit_container = config.get(consts.SLACK_JSON_PERMIT_BOT_CONTAINER, False)
        self._permit_list = config.get(consts.SLACK_JSON_PERMIT_BOT_LIST, False)
        self._permitted_users = config.get(consts.SLACK_JSON_PERMITTED_USERS, False)
        self._base_url = consts.SLACK_BASE_URL

        self._verification_token = self._state.get("token")
        self._interval = self._validate_integers(
            self, config.get("response_poll_interval", 30), consts.SLACK_RESP_POLL_INTERVAL_KEY
        )
        if self._interval is None:
            return self.get_status()

        self._timeout = self._validate_integers(
            self, config.get("timeout", 30), consts.SLACK_TIMEOUT_KEY
        )
        if self._timeout is None:
            return self.get_status()

        ret_val, ph_base_url = self._get_phantom_base_url_slack(self)
        if phantom.is_fail(ret_val):
            return ret_val
        ph_base_url += "/" if not ph_base_url.endswith("/") else ""

        # Storing Bot file required data in state file
        self._state["ph_base_url"] = ph_base_url
        try:
            self._state[consts.SLACK_JSON_PH_AUTH_TOKEN] = (
                self.encrypt_state(self._ph_auth_token, "ph_auth") if self._ph_auth_token else None
            )
            self._state[consts.SLACK_JSON_BOT_TOKEN] = (
                self.encrypt_state(self._bot_token, "bot") if self._bot_token else None
            )
            self._state[consts.SLACK_JSON_SOCKET_TOKEN] = (
                self.encrypt_state(self._socket_token, "socket") if self._socket_token else None
            )
        except Exception as e:
            self.debug_print(
                f"{consts.SLACK_ENCRYPTION_ERROR}: {self._get_error_message_from_exception(e)}"
            )
            return self.set_status(phantom.APP_ERROR, consts.SLACK_ENCRYPTION_ERROR)
        self._state[consts.SLACK_STATE_IS_ENCRYPTED] = True
        self._state[consts.SLACK_JSON_PERMIT_BOT_ACT] = self._permit_act
        self._state[consts.SLACK_JSON_PERMIT_BOT_PLAYBOOK] = self._permit_playbook
        self._state[consts.SLACK_JSON_PERMIT_BOT_CONTAINER] = self._permit_container
        self._state[consts.SLACK_JSON_PERMIT_BOT_LIST] = self._permit_list
        self._state[consts.SLACK_JSON_PERMITTED_USERS] = self._permitted_users

        # Decrypting data from state file
        if self._state.get(consts.SLACK_STATE_IS_ENCRYPTED):
            try:
                if self._verification_token:
                    self._verification_token = self.decrypt_state(
                        self._verification_token, "verification"
                    )
            except Exception as e:
                self.debug_print(
                    f"{consts.SLACK_DECRYPTION_ERROR}: {self._get_error_message_from_exception(e)}"
                )
                return self.set_status(phantom.APP_ERROR, consts.SLACK_DECRYPTION_ERROR)

        return phantom.APP_SUCCESS

    def finalize(self):
        # Encrypting tokens
        try:
            if self._verification_token:
                self._state["token"] = self.encrypt_state(self._verification_token, "verification")

            if self._bot_token:
                self._state[consts.SLACK_JSON_BOT_TOKEN] = self.encrypt_state(
                    self._bot_token, "bot"
                )

            if self._socket_token:
                self._state[consts.SLACK_JSON_SOCKET_TOKEN] = self.encrypt_state(
                    self._socket_token, "socket"
                )

            if self._ph_auth_token:
                self._state[consts.SLACK_JSON_PH_AUTH_TOKEN] = self.encrypt_state(
                    self._ph_auth_token, "ph_auth"
                )

        except Exception as e:
            self.debug_print(
                f"{consts.SLACK_ENCRYPTION_ERROR}: {self._get_error_message_from_exception(e)}"
            )
            return self.set_status(phantom.APP_ERROR, consts.SLACK_ENCRYPTION_ERROR)

        self._state[consts.SLACK_STATE_IS_ENCRYPTED] = True
        self.save_state(self._state)
        _save_app_state(self._state, self.get_asset_id(), self)

        return phantom.APP_SUCCESS

    def _get_phantom_base_url_slack(self, action_result):
        base_url = self.get_phantom_base_url()
        rest_url = consts.SLACK_PHANTOM_SYS_INFO_URL.format(
            url=base_url if base_url.endswith("/") else base_url + "/"
        )

        ret_val, resp_json = self._make_rest_call(action_result, rest_url, False)

        if phantom.is_fail(ret_val):
            return RetVal(ret_val)

        phantom_base_url = resp_json.get("base_url")

        if not phantom_base_url:
            return RetVal(
                action_result.set_status(phantom.APP_ERROR, consts.SLACK_ERROR_BASE_URL_NOT_FOUND)
            )

        return RetVal(phantom.APP_SUCCESS, phantom_base_url)

    def _process_empty_reponse(self, response, action_result):
        if response.status_code == 200:
            return RetVal(phantom.APP_SUCCESS, {})

        return RetVal(
            action_result.set_status(
                phantom.APP_ERROR,
                consts.SLACK_ERROR_EMPTY_RESPONSE.format(code=response.status_code),
            ),
            None,
        )

    def _process_html_response(self, response, action_result):
        # An html response, is bound to be an error
        status_code = response.status_code

        try:
            soup = BeautifulSoup(response.text, "html.parser")

            # Remove the script, style, footer and navigation part from the HTML message
            for element in soup(["script", "style", "footer", "nav"]):
                element.extract()

            error_text = soup.text
            split_lines = error_text.split("\n")
            split_lines = [x.strip() for x in split_lines if x.strip()]
            error_text = "\n".join(split_lines)
        except Exception:
            error_text = consts.SLACK_UNABLE_TO_PARSE_ERROR_DETAILS

        message = f"Status Code: {status_code}. Data from server:\n{error_text}\n"

        message = message.replace("{", "{{").replace("}", "}}")

        return RetVal(action_result.set_status(phantom.APP_ERROR, message), None)

    def _process_json_response(self, r, action_result):
        # Try a json parse
        try:
            resp_json = r.json()
        except Exception as e:
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR,
                    consts.SLACK_ERROR_UNABLE_TO_PARSE_JSON_RESPONSE.format(
                        error=self._get_error_message_from_exception(e)
                    ),
                ),
                None,
            )

        if not isinstance(resp_json, dict):
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_UNABLE_TO_DECODE_JSON_RESPONSE
                ),
                None,
            )

        # Slack Web API success requires both a successful HTTP status and ok=true.
        if 200 <= r.status_code < 300 and resp_json.get("ok") is True:
            return RetVal(phantom.APP_SUCCESS, resp_json)

        action_result.add_data(resp_json)

        error = resp_json.get("error", "")
        if error == "invalid_auth":
            error = consts.SLACK_ERROR_BOT_TOKEN_INVALID
        elif error == "not_in_channel":
            error = consts.SLACK_ERROR_NOT_IN_CHANNEL
        elif not error:
            error = f"{consts.SLACK_ERROR_FROM_SERVER} (HTTP status {r.status_code})"

        return RetVal(action_result.set_status(phantom.APP_ERROR, error), None)

    def _process_response(self, r, action_result):
        # store the r_text in debug data, it will get dumped in the logs if an error occurs
        if hasattr(action_result, "add_debug_data"):
            if r is not None:
                action_result.add_debug_data({"r_status_code": r.status_code})
                action_result.add_debug_data({"r_text": r.text})
                action_result.add_debug_data({"r_headers": r.headers})
            else:
                action_result.add_debug_data({"r_text": "r is None"})
                return RetVal(
                    action_result.set_status(
                        phantom.APP_ERROR, consts.SLACK_ERROR_NO_RESPONSE_FROM_SERVER
                    ),
                    None,
                )

        # There are just too many differences in the response to handle all of them in the same function
        if "json" in r.headers.get("Content-Type", ""):
            return self._process_json_response(r, action_result)

        if "html" in r.headers.get("Content-Type", ""):
            return self._process_html_response(r, action_result)

        # it's not an html or json, handle if it is a successfull empty reponse
        if not r.text:
            return self._process_empty_reponse(r, action_result)

        # everything else is actually an error at this point
        message = "Can't process response from server. Status Code: {} Data from server: {}".format(
            r.status_code, r.text.replace("{", "{{").replace("}", "}}")
        )

        return RetVal(action_result.set_status(phantom.APP_ERROR, message), None)

    def _get_error_message_from_exception(self, e):
        """This method is used to get appropriate error message from the exception.
        :param e: Exception object
        :return: error message
        """
        error_code = None
        error_message = consts.SLACK_ERROR_MESSAGE_UNAVAILABLE

        self.error_print("Error occurred.", e)

        try:
            if hasattr(e, "args"):
                if len(e.args) > 1:
                    error_code = e.args[0]
                    error_message = e.args[1]
                elif len(e.args) == 1:
                    error_message = e.args[0]
        except Exception as e:
            self.error_print(f"Error occurred while fetching exception information. Details: {e!s}")

        if not error_code:
            error_text = f"Error Message: {error_message}"
        else:
            error_text = f"Error Code: {error_code}. Error Message: {error_message}"

        return error_text

    def _make_rest_call(
        self, action_result, rest_url, verify, method=requests.get, headers={}, body={}
    ):
        try:
            r = method(rest_url, verify=verify, headers=headers, data=json.dumps(body))
        except Exception as e:
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR,
                    f"{consts.SLACK_ERROR_REST_CALL_FAILED}. {self._get_error_message_from_exception(e)}",
                ),
                None,
            )

        try:
            resp_json = r.json()
        except Exception:
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_UNABLE_TO_DECODE_JSON_RESPONSE
                ),
                None,
            )

        if not isinstance(resp_json, dict):
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_UNABLE_TO_DECODE_JSON_RESPONSE
                ),
                None,
            )

        if "failed" in resp_json:
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR,
                    "{}. Message: {}".format(
                        consts.SLACK_ERROR_REST_CALL_FAILED, resp_json.get("message", "NA")
                    ),
                ),
                None,
            )

        if 200 <= r.status_code <= 399:
            return RetVal(phantom.APP_SUCCESS, resp_json)

        details = "NA"

        if resp_json:
            details = json.dumps(resp_json).replace("{", "{{").replace("}", "}}")

        return RetVal(
            action_result.set_status(
                phantom.APP_ERROR,
                f"Error from server: Status code: {r.status_code} Details: {details}",
            ),
            None,
        )

    def _make_slack_rest_call(self, action_result, endpoint, body, headers={}, files={}):
        body.update({"token": self._bot_token})
        # send api call to slack
        try:
            response = requests.post(
                f"{self._base_url}{endpoint}",
                data=body,
                headers=headers,
                files=files,
                timeout=consts.SLACK_DEFAULT_TIMEOUT,
            )
        except Exception as e:
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR,
                    f"{consts.SLACK_ERROR_SERVER_CONNECTION}. {self._get_error_message_from_exception(e)}",
                ),
                None,
            )

        return self._process_response(response, action_result)

    def _upload_to_external_url(self, action_result, upload_url, file_content):
        """Upload file bytes to the Slack-provided external upload URL."""
        headers = {"Content-Type": "application/octet-stream"}
        try:
            response = requests.post(
                upload_url, data=file_content, headers=headers, timeout=consts.SLACK_DEFAULT_TIMEOUT
            )
        except Exception as e:
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR,
                    f"Failed to upload file: {self._get_error_message_from_exception(e)}",
                ),
                None,
            )

        if 200 <= response.status_code < 300:  # only accept 2xx status codes
            return RetVal(phantom.APP_SUCCESS, response.text)

        return RetVal(
            action_result.set_status(
                phantom.APP_ERROR,
                f"File upload failed with status {response.status_code}: {response.text}",
            ),
            None,
        )

    def _validate_integers(self, action_result, parameter, key, allow_zero=False):
        """Validate the provided input parameter value is a non-zero positive integer and returns the integer value of the parameter itself.

        Parameters:
            :param action_result: object of ActionResult class
            :param parameter: input parameter
            :param key: input parameter message key
            :allow_zero: whether zero should be considered as valid value or not
            :return: integer value of the parameter or None in case of failure

        Returns:
            :return: integer value of the parameter
        """
        try:
            if not float(parameter).is_integer():
                action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_INVALID_INT.format(key=key)
                )
                return None

            parameter = int(parameter)
        except Exception:
            action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_INVALID_INT.format(key=key)
            )
            return None

        if parameter < 0:
            action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_NEGATIVE_INT.format(key=key)
            )
            return None
        if not allow_zero and parameter == 0:
            action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_NEGATIVE_AND_ZERO_INT.format(key=key)
            )
            return None

        return parameter

    def _test_connectivity(self, param):
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        ret_val, resp_json = self._make_slack_rest_call(action_result, consts.SLACK_AUTH_TEST, {})

        if not ret_val:
            self.save_progress(consts.SLACK_ERROR_TEST_CONNECTIVITY_FAILED)
            return ret_val

        action_result.add_data(resp_json)

        self.save_progress(
            "Auth check to Slack passed. Configuring app for team, {}".format(
                resp_json.get("team", "Unknown Team")
            )
        )

        bot_username = resp_json.get("user")
        bot_user_id = resp_json.get("user_id")

        self.save_progress(f"Got username, {bot_username}, and user ID, {bot_user_id}, for the bot")

        self._state["bot_name"] = bot_username
        self._state["bot_id"] = bot_user_id

        self.save_progress(consts.SLACK_SUCCESSFULLY_TEST_CONNECTIVITY_PASSED)

        return action_result.set_status(phantom.APP_SUCCESS)

    def _create_channel(self, param):
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        user_token = self.get_config().get("user_token")
        self.debug_print("Inside create channel action")

        if not user_token:
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_USER_TOKEN_NOT_PROVIDED
            )

        headers = {"Authorization": f"Bearer {user_token}", "Content-Type": "application/json"}

        params = {"name": param["name"], "token": user_token, "validate": True}
        endpoint = f"{consts.SLACK_BASE_URL}{consts.SLACK_CHANNEL_CREATE_ENDPOINT}"

        # private channel
        channel_type = param.get("channel_type", "public")
        if channel_type not in ["public", "private"]:
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_INVALID_CHANNEL_TYPE
            )
        if channel_type == "private":
            params.update({"is_private": True})

        self.debug_print("Making rest call to create channel")
        ret_val, resp_json = self._make_rest_call(
            action_result, endpoint, True, method=requests.post, headers=headers, body=params
        )

        if not ret_val:
            return ret_val

        if not resp_json.get("ok", True):
            error = resp_json.get("error", "N/A")
            error_details = resp_json.get("detail", "")
            if error_details:
                error_message = (
                    f"{consts.SLACK_ERROR_CREATING_CHANNEL}: {error}\r\nDetails: {error_details}"
                )
            else:
                error_message = f"{consts.SLACK_ERROR_CREATING_CHANNEL}: {error}"
            return action_result.set_status(phantom.APP_ERROR, error_message)

        action_result.add_data(resp_json)

        return action_result.set_status(
            phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_CHANNEL_CREATED
        )

    def _list_channels(self, param):
        self.debug_print("param", param)
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        limit = self._validate_integers(
            action_result, param.get("limit", consts.SLACK_DEFAULT_LIMIT), consts.SLACK_LIMIT_KEY
        )
        if limit is None:
            return action_result.get_status()

        ret_val, resp_json = self._paginator(
            action_result, consts.SLACK_LIST_CHANNEL, "channels", limit=limit
        )

        if not ret_val:
            return action_result.get_status()

        action_result.add_data(resp_json)

        channels = resp_json.get("channels", [])

        for chan in channels:
            name = chan.get("name", "unknownchannel")
            chan["name"] = f"#{name}"

        action_result.set_summary({"num_public_channels": len(channels)})

        return action_result.set_status(phantom.APP_SUCCESS)

    def _paginator(self, action_result, endpoint, key, body=None, limit=None, allow_empty=False):
        """Fetch results from multiple API calls using pagination for the given endpoint

        Args:
            action_result : Object of ActionResult class
            endpoint : REST endpoint that needs to be attended to the address
            limit : User specified maximum number of events to be returned

        Returns:
            results : The aggregated response
        """
        if body is None:
            body = {}
        body.update({"limit": consts.SLACK_DEFAULT_LIMIT})
        results = {}
        seen_cursors = set()

        for _ in range(consts.SLACK_MAX_PAGINATION_PAGES):
            ret_val, resp_json = self._make_slack_rest_call(action_result, endpoint, body)

            if not ret_val:
                return phantom.APP_ERROR, None

            key_result_value = resp_json.get(key, [])

            if not results:
                if not key_result_value and not allow_empty:
                    return (
                        action_result.set_status(
                            phantom.APP_ERROR,
                            consts.SLACK_ERROR_DATA_NOT_FOUND_IN_OUTPUT.format(
                                key=("users" if key == "members" else key)
                            ),
                        ),
                        None,
                    )
                results = resp_json
                results.setdefault(key, [])
            else:
                results[key].extend(key_result_value)

            result_length = len(results[key])

            if limit and result_length >= limit:
                results[key] = results[key][:limit]
                return phantom.APP_SUCCESS, results

            # set the next cursor
            next_cursor = resp_json.get("response_metadata", {}).get("next_cursor", "")

            if not next_cursor:
                break

            if not key_result_value or next_cursor in seen_cursors:
                return action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_PAGINATION_LIMIT.format(endpoint=endpoint)
                ), None

            seen_cursors.add(next_cursor)
            body.update({"cursor": next_cursor})
        else:
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_PAGINATION_LIMIT.format(endpoint=endpoint)
            ), None

        return phantom.APP_SUCCESS, results

    def _is_channel_id(self, destination):
        """Determine if the provided destination already represents a channel/user ID.

        Returns True if destination is an actual ID (C..., G..., D..., U..., W...).
        Returns False if destination is a name (#channel, @user, or plain text).
        """
        if not destination:
            return False

        # If it starts with @ or #, it's a name, not an ID
        if destination.startswith(("@", "#")):
            return False

        first_char = destination[:1]

        # Channel IDs: C (public), G (private/group), D (direct message)
        # User IDs: U, W
        if first_char in {"C", "G", "D", "U", "W"}:
            return True

        return False

    def _get_channel_id_from_name(self, action_result, channel_name):
        """Resolve a Slack channel name to its ID using the conversations.list API."""
        if not channel_name:
            return None

        name_to_find = channel_name.lstrip("#").lower()
        request_body = {"limit": 200, "types": "public_channel,private_channel"}

        seen_cursors = set()
        for _ in range(consts.SLACK_MAX_PAGINATION_PAGES):
            ret_val, resp_json = self._make_slack_rest_call(
                action_result, consts.SLACK_LIST_CHANNEL, request_body
            )

            if not ret_val:
                return None

            channels = resp_json.get("channels", [])

            for channel in channels:
                if channel.get("name", "").lower() == name_to_find:
                    return channel.get("id")

            next_cursor = resp_json.get("response_metadata", {}).get("next_cursor", "")

            if not next_cursor:
                break

            if next_cursor in seen_cursors:
                action_result.set_status(
                    phantom.APP_ERROR,
                    consts.SLACK_ERROR_PAGINATION_LIMIT.format(endpoint=consts.SLACK_LIST_CHANNEL),
                )
                return None
            seen_cursors.add(next_cursor)
            request_body["cursor"] = next_cursor
        else:
            action_result.set_status(
                phantom.APP_ERROR,
                consts.SLACK_ERROR_PAGINATION_LIMIT.format(endpoint=consts.SLACK_LIST_CHANNEL),
            )
            return None

        action_result.set_status(
            phantom.APP_ERROR, consts.SLACK_ERROR_CHANNEL_NOT_FOUND.format(name=channel_name)
        )
        return None

    def _get_user_id_from_name(self, action_result, user_name):
        """Resolve a Slack user name to its ID using the users.list API."""
        if not user_name:
            return None

        name_to_find = user_name.lstrip("@").lower()
        request_body = {"limit": 200}

        seen_cursors = set()
        for _ in range(consts.SLACK_MAX_PAGINATION_PAGES):
            ret_val, resp_json = self._make_slack_rest_call(
                action_result, consts.SLACK_USER_LIST, request_body
            )

            if not ret_val:
                return None

            users = resp_json.get("members", [])

            for user in users:
                if user.get("name", "").lower() == name_to_find:
                    return user.get("id")

            next_cursor = resp_json.get("response_metadata", {}).get("next_cursor", "")

            if not next_cursor:
                break

            if next_cursor in seen_cursors:
                action_result.set_status(
                    phantom.APP_ERROR,
                    consts.SLACK_ERROR_PAGINATION_LIMIT.format(endpoint=consts.SLACK_USER_LIST),
                )
                return None
            seen_cursors.add(next_cursor)
            request_body["cursor"] = next_cursor
        else:
            action_result.set_status(
                phantom.APP_ERROR,
                consts.SLACK_ERROR_PAGINATION_LIMIT.format(endpoint=consts.SLACK_USER_LIST),
            )
            return None

        action_result.set_status(
            phantom.APP_ERROR, consts.SLACK_ERROR_USER_NOT_FOUND.format(name=user_name)
        )
        return None

    def _get_dm_channel_id(self, action_result, user_id):
        """Open a direct message channel with a user and return the channel ID."""
        if not user_id:
            return None

        request_body = {"users": user_id}

        self.debug_print(f"Opening DM channel with user {user_id}")
        ret_val, resp_json = self._make_slack_rest_call(
            action_result, consts.SLACK_CONVERSATIONS_OPEN, request_body
        )

        if not ret_val:
            return None

        channel = resp_json.get("channel", {})
        channel_id = channel.get("id")

        if not channel_id:
            action_result.set_status(phantom.APP_ERROR, consts.SLACK_ERROR_OPENING_DM_CHANNEL)
            return None

        return channel_id

    def _list_users(self, param):
        self.debug_print("param", param)
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        limit = self._validate_integers(
            action_result, param.get("limit", consts.SLACK_DEFAULT_LIMIT), consts.SLACK_LIMIT_KEY
        )
        if limit is None:
            return action_result.get_status()

        ret_val, resp_json = self._paginator(
            action_result, consts.SLACK_USER_LIST, "members", limit=limit
        )

        if not ret_val:
            return action_result.get_status()

        action_result.add_data(resp_json)

        users = resp_json.get("members", [])

        for user in users:
            name = user.get("name", "unknownuser")
            user["name"] = f"@{name}"

        action_result.set_summary({"num_users": len(users)})

        return action_result.set_status(phantom.APP_SUCCESS)

    def _get_user(self, param):
        self.debug_print("param", param)
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        user_id = param.get("user_id")
        email_address = param.get("email_address")
        if not user_id and not email_address:
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_NO_USERID_OR_EMAIL
            )
        # Initialize variables to satisfy static analyzers
        ret_val = None
        resp_json = None
        if user_id:
            if not user_id.startswith("U") and not user_id.startswith("W"):
                return action_result.set_status(phantom.APP_ERROR, consts.SLACK_ERROR_NOT_A_USER_ID)

            ret_val, resp_json = self._make_slack_rest_call(
                action_result, consts.SLACK_USER_INFO, {"user": user_id}
            )

        elif email_address:
            bot_token = self._bot_token

            if not bot_token:
                return action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_USER_TOKEN_NOT_PROVIDED
                )
            endpoint = f"{consts.SLACK_BASE_URL}{consts.SLACK_USER_LOOKUP_BY_EMAIL}?email={quote(email_address, safe='')}"

            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {bot_token}"}

            self.debug_print("Making rest call to lookup user")

            ret_val, resp_json = self._make_rest_call(
                action_result, endpoint, True, method=requests.get, headers=headers
            )

        if not ret_val:
            message = action_result.get_message()
            if message:
                error_message = f"{consts.SLACK_ERROR_FETCHING_USER}: {message}"
            else:
                error_message = consts.SLACK_ERROR_FETCHING_USER
            return action_result.set_status(phantom.APP_ERROR, error_message)

        action_result.add_data(resp_json)

        user = resp_json.get("user")

        if not user:
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_DATA_NOT_FOUND_IN_OUTPUT.format(key="User")
            )

        name = user.get("name", "")
        user["name"] = f"@{name}"

        return action_result.set_status(
            phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_USER_DATA_RETRIEVED
        )

    def _invite_users(self, param):
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        user_token = self.get_config().get("user_token")
        self.debug_print("Inside invite user action")

        if not user_token:
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_USER_TOKEN_NOT_PROVIDED
            )

        headers = {"Authorization": f"Bearer {user_token}", "Content-Type": "application/json"}

        users = [x.strip() for x in param["users"].split(",")]
        users = list(filter(None, users))
        if not users:
            return action_result.set_status(phantom.APP_ERROR, consts.SLACK_ERROR_INVALID_USER)

        params = {"users": users, "channel": param["channel_id"], "token": user_token}

        endpoint = f"{consts.SLACK_BASE_URL}{consts.SLACK_INVITE_TO_CHANNEL}"
        self.debug_print("Making rest call to invite user")
        ret_val, resp_json = self._make_rest_call(
            action_result, endpoint, True, method=requests.post, headers=headers, body=params
        )

        if not ret_val:
            return ret_val

        if not resp_json.get("ok", True):
            error = resp_json.get("error", "N/A")
            error_details = resp_json.get("detail", "")
            if error_details:
                error_message = (
                    f"{consts.SLACK_ERROR_INVITING_CHANNEL}: {error}\r\nDetails: {error_details}"
                )
            else:
                error_message = f"{consts.SLACK_ERROR_INVITING_CHANNEL}: {error}"
            return action_result.set_status(phantom.APP_ERROR, error_message)

        action_result.add_data(resp_json)

        return action_result.set_status(phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_INVITE_SENT)

    def _send_message(self, param):
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        params = {"channel": param["destination"]}

        if "message" not in param and "blocks" not in param:
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_BLOCKS_OR_MESSAGE_REQD
            )

        if "message" in param:
            message = param["message"]

            if len(message) > consts.SLACK_MESSAGE_LIMIT:
                return action_result.set_status(
                    phantom.APP_ERROR,
                    consts.SLACK_ERROR_MESSAGE_TOO_LONG.format(limit=consts.SLACK_MESSAGE_LIMIT),
                )

            params["text"] = message

        if "blocks" in param:
            params["blocks"] = param["blocks"]

        params["link_names"] = param.get("link_names", False)

        if "parent_message_ts" in param:
            # Support for replying in thread
            params["thread_ts"] = param.get("parent_message_ts")

            if "reply_broadcast" in param:
                params["reply_broadcast"] = param.get("reply_broadcast", False)

        self.debug_print("Making rest call to send message")
        ret_val, resp_json = self._make_slack_rest_call(
            action_result, consts.SLACK_SEND_MESSAGE, params
        )

        if not ret_val:
            message = action_result.get_message()
            if message:
                error_message = f"{consts.SLACK_ERROR_SENDING_MESSAGE}: {message}"
            else:
                error_message = consts.SLACK_ERROR_SENDING_MESSAGE
            return action_result.set_status(phantom.APP_ERROR, error_message)

        action_result.add_data(resp_json)

        return action_result.set_status(phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_MESSAGE_SENT)

    def _add_reaction(self, param):
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        emoji = param["emoji"]

        params = {"channel": param["destination"], "name": emoji, "timestamp": param["message_ts"]}

        self.debug_print("Making rest call to add reaction")
        ret_val, resp_json = self._make_slack_rest_call(
            action_result, consts.SLACK_ADD_REACTION, params
        )

        if not ret_val:
            message = action_result.get_message()
            if message:
                error_message = f"{consts.SLACK_ERROR_ADDING_REACTION}: {message}"
            else:
                error_message = consts.SLACK_ERROR_ADDING_REACTION
            return action_result.set_status(phantom.APP_ERROR, error_message)

        action_result.add_data(resp_json)

        return action_result.set_status(
            phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_REACTION_ADDED
        )

    def _upload_file(self, param):
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        filetype = param.get("filetype")
        destination = param["destination"].split(",")
        destinations = [value.strip() for value in destination if value.strip()]

        conversation_ids = []

        for destination in destinations:
            if self._is_channel_id(destination):
                # It's already an ID - check if it's a user ID that needs DM channel conversion
                if destination.startswith(("U", "W")):
                    self.debug_print(f"User ID '{destination}' provided, opening DM channel")
                    dm_channel_id = self._get_dm_channel_id(action_result, destination)
                    if not dm_channel_id:
                        return action_result.get_status()
                    conversation_ids.append(dm_channel_id)
                else:
                    conversation_ids.append(destination)
            else:
                # name provided.
                if destination.startswith("@"):
                    # user name - resolve to user ID, then to DM channel ID
                    self.debug_print(f"User name '{destination}' provided, resolving to user ID")
                    user_id = self._get_user_id_from_name(action_result, destination)
                    if not user_id:
                        return action_result.get_status()

                    self.debug_print(f"User ID '{user_id}' resolved, opening DM channel")
                    dm_channel_id = self._get_dm_channel_id(action_result, user_id)
                    if not dm_channel_id:
                        return action_result.get_status()
                    conversation_ids.append(dm_channel_id)
                else:
                    # Channel name - resolve to channel ID
                    self.debug_print(
                        f"Channel name '{destination}' provided, resolving to channel ID"
                    )
                    channel_id = self._get_channel_id_from_name(action_result, destination)
                    if not channel_id:
                        return action_result.get_status()
                    conversation_ids.append(channel_id)

        caption = param.get("caption", "Uploaded from Splunk SOAR")
        file_name = param.get("filename")
        parent_ts = param.get("parent_message_ts")

        file_bytes = None
        file_length = None

        if "file" in param:
            vault_id = param.get("file")

            # check the vault for a file with the supplied ID
            try:
                success, message, vault_meta_info = ph_rules.vault_info(vault_id=vault_id)
                vault_meta_info = list(vault_meta_info)
                if not success or not vault_meta_info:
                    error_msg = f" Error Details: {unquote(message)}" if message else ""
                    return action_result.set_status(
                        phantom.APP_ERROR,
                        "{}.{}".format(
                            consts.SLACK_ERROR_UNABLE_TO_FETCH_FILE.format(key="info"), error_msg
                        ),
                    )
            except Exception as e:
                err = self._get_error_message_from_exception(e)
                return action_result.set_status(
                    phantom.APP_ERROR,
                    "{}. {}".format(
                        consts.SLACK_ERROR_UNABLE_TO_FETCH_FILE.format(key="info"), err
                    ),
                )

            # phantom vault file path
            file_path = vault_meta_info[0].get("path")
            if not file_path:
                return action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_UNABLE_TO_FETCH_FILE.format(key="path")
                )

            vault_file_name = vault_meta_info[0].get("name")
            if not vault_file_name:
                return action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_UNABLE_TO_FETCH_FILE.format(key="name")
                )

            if not file_name:
                file_name = vault_file_name
            try:
                with open(file_path, "rb") as file_handle:
                    file_bytes = file_handle.read()
            except Exception as e:
                err = self._get_error_message_from_exception(e)
                return action_result.set_status(
                    phantom.APP_ERROR, f"Unable to read vault file: {err}"
                )
            file_length = len(file_bytes)

        elif "content" in param:
            content = param.get("content", "")
            file_bytes = content.encode("utf-8")
            file_length = len(file_bytes)
            if not filetype:
                filetype = "text"
            if not file_name:
                file_name = f"{filetype} snippet"
        else:
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_FILE_OR_CONTENT_NOT_PROVIDED
            )

        if file_length is None or file_length <= 0:
            return action_result.set_status(
                phantom.APP_ERROR, "File size must be greater than zero"
            )

        # request an external upload URL
        upload_request_body = {"filename": file_name, "length": file_length}
        if filetype:
            upload_request_body["snippet_type"] = filetype

        self.debug_print("Requesting external upload URL from Slack")
        ret_val, upload_url_resp = self._make_slack_rest_call(
            action_result, consts.SLACK_GET_UPLOAD_URL, upload_request_body
        )
        if not ret_val:
            return action_result.get_status()

        upload_url = upload_url_resp.get("upload_url")
        file_id = upload_url_resp.get("file_id")

        if not upload_url or not file_id:
            return action_result.set_status(
                phantom.APP_ERROR,
                "Slack response did not include upload_url or file_id required for file upload",
            )

        # upload content to the presigned URL
        self.debug_print("Uploading file content to Slack-provided upload URL")
        ret_val, _ = self._upload_to_external_url(action_result, upload_url, file_bytes)
        if not ret_val:
            return action_result.get_status()

        # complete the upload and share the file
        files_entry = [{"id": file_id, "title": file_name}]

        complete_payload = {
            "files": json.dumps(files_entry),
            "channels": ",".join(conversation_ids),
            "initial_comment": caption,
        }

        if parent_ts:
            complete_payload["thread_ts"] = parent_ts

        self.debug_print("Completing external file upload")
        ret_val, resp_json = self._make_slack_rest_call(
            action_result, consts.SLACK_COMPLETE_UPLOAD, complete_payload
        )

        if not ret_val:
            message = action_result.get_message()
            if message:
                error_message = f"{consts.SLACK_ERROR_UPLOADING_FILE}: {message}"
            else:
                error_message = consts.SLACK_ERROR_UPLOADING_FILE
            return action_result.set_status(phantom.APP_ERROR, error_message)

        file_list = resp_json.get("files", [])
        file_json = file_list[0] if file_list else resp_json.get("file", {})

        thumbnail_dict = {}
        pop_list = []

        for key, value in list(file_json.items()):
            if key.startswith("thumb"):
                pop_list.append(key)

                name_arr = key.split("_")

                thumb_name = f"{name_arr[0]}_{name_arr[1]}"

                if thumb_name not in thumbnail_dict:
                    thumbnail_dict[thumb_name] = {}

                thumb_dict = thumbnail_dict[thumb_name]

                if len(name_arr) == 2:
                    thumb_dict["img_url"] = value

                elif len(name_arr) > 2 and name_arr[2] == "w":
                    thumb_dict["width"] = value

                elif len(name_arr) > 2 and name_arr[2] == "h":
                    thumb_dict["height"] = value

            elif key == "initial_comment":
                resp_json["caption"] = value
                pop_list.append(key)

            elif key in ["channels", "ims", "groups"]:
                if "destinations" not in resp_json:
                    resp_json["destinations"] = []

                resp_json["destinations"] += value

                pop_list.append(key)

            elif key == "username":
                pop_list.append(key)

            elif key == "user":
                resp_json["sender"] = value
                pop_list.append(key)

        for poppee in pop_list:
            file_json.pop(poppee, None)

        resp_json["thumbnails"] = thumbnail_dict
        resp_json["file"] = file_json

        action_result.add_data(resp_json)

        return action_result.set_status(phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_FILE_UPLOAD)

    def _stop_bot(self, param):
        self.debug_print("Inside stop bot action")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        pid = self._state.get("pid")
        self.debug_print(f"PID of Bot : {pid}")
        if pid:
            self._state.pop("pid")
            try:
                ps_out = sh.ps("ww", pid)  # pylint: disable=E1101  # type: ignore[attr-defined]
                matched_pid, _ = _find_slack_bot_process(ps_out, self.get_asset_id(), pid)
                if matched_pid:
                    try:
                        sh.kill(pid)  # pylint: disable=E1101
                        return action_result.set_status(
                            phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_SLACKBOT_STOPPED
                        )
                    except Exception:
                        return action_result.set_status(
                            phantom.APP_ERROR, consts.SLACK_ERROR_COUDNT_STOP_SLACKBOT
                        )
            except Exception:
                return action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_SLACKBOT_NOT_RUNNING
                )
        else:
            try:
                ps_out = sh.ps("ww", "aux")  # pylint: disable=E1101  # type: ignore[attr-defined]
                pid, _ = _find_slack_bot_process(ps_out, self.get_asset_id())
                if not pid:
                    return action_result.set_status(
                        phantom.APP_ERROR, consts.SLACK_ERROR_SLACKBOT_NOT_RUNNING
                    )
                try:
                    sh.kill(pid)  # pylint: disable=E1101
                    return action_result.set_status(
                        phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_SLACKBOT_STOPPED
                    )
                except Exception:
                    return action_result.set_status(
                        phantom.APP_ERROR, consts.SLACK_ERROR_COUDNT_STOP_SLACKBOT
                    )
            except Exception:
                return action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_SLACKBOT_NOT_RUNNING
                )

    def _on_poll(self, param):
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))
        ret_val, resp_json = self._make_slack_rest_call(action_result, consts.SLACK_AUTH_TEST, {})
        if not ret_val:
            return ret_val

        bot_id = resp_json.get("user_id")
        bot_username = resp_json.get("user")

        if not bot_id:
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_COULD_NOT_GET_BOT_ID
            )

        # we need to save the bot username and bot id to state file in case test connectivity has not been run
        # certain bot actions will fail if these values do not exist in the state file loaded at bot start
        self._state["bot_name"] = bot_username
        self._state["bot_id"] = bot_id
        self.save_state(self._state)

        # we are using container count to decide if we will restart the bot or not
        container_count = int(param.get("container_count"))

        asset_id = self.get_asset_id()
        pid = self._state.get("pid")
        if pid:
            try:
                ps_out = sh.ps("ww", pid)  # pylint: disable=E1101  # type: ignore[attr-defined]
                matched_pid, _ = _find_slack_bot_process(ps_out, asset_id, pid)
                if not matched_pid:
                    raise RuntimeError("Recorded SlackBot PID does not belong to this asset")
                # use manual on poll action to 'reload' state file into slack_bot.py
                if self.is_poll_now():
                    self.save_progress(f"Container Count: {container_count}")
                    if container_count == 1234:
                        sh.kill(pid)
                        self.save_progress(
                            f"Container count set to 1234, stopping slack_bot.py at pid {pid}"
                        )
                    elif container_count == int(pid):
                        sh.kill(pid)
                        self.save_progress("pid passed in as container count, stopping bot")
                        return action_result.set_status(phantom.APP_SUCCESS, "bot has been stopped")
                    else:
                        self.save_progress(
                            "HINT: Set Maximum Containers to 1234 to restart slackbot, or set to PID to stop slackbot"
                        )

                self.save_progress(f"Detected SlackBot running with pid {pid}")
                return action_result.set_status(
                    phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_SLACKBOT_RUNNING
                )
            except Exception:
                pass

        app_version = self.get_app_json().get("app_version", "")
        app_id = self.get_app_id()

        try:
            ps_out = sh.ps("ww", "aux")  # pylint: disable=E1101  # type: ignore[attr-defined]
            old_pid, process_line = _find_slack_bot_process(ps_out, asset_id)
            if old_pid and app_version not in process_line:
                self.save_progress(
                    f"Found an old version of slackbot running with pid {old_pid}, going to kill it"
                )
                sh.kill(old_pid)  # pylint: disable=E1101
            elif old_pid:
                self._state["pid"] = int(old_pid)
                return action_result.set_status(
                    phantom.APP_SUCCESS, consts.SLACK_ERROR_SLACKBOT_RUNNING_WITH_SAME_BOT_TOKEN
                )
        except Exception:
            pass

        slack_bot_filename = str(Path(os.path.realpath(__file__)).parent / "slack_bot.py")

        # check if the socket token is valid
        headers = {"Authorization": f"Bearer {self._socket_token}"}
        url = f"{consts.SLACK_BASE_URL}apps.connections.open"
        resp = requests.post(url, headers=headers, timeout=30)
        resp = resp.json()

        if not resp.get("ok"):
            self.save_progress("Failed to start Slack Bot")
            return action_result.set_status(phantom.APP_ERROR, consts.SLACK_SOCKET_TOKEN_ERROR)

        self.save_progress("Starting SlackBot")

        phenv_path = shutil.which("phenv")

        if phenv_path:
            cmd = [phenv_path, "python3", slack_bot_filename, asset_id, app_version, app_id]
            self.save_progress("Using phenv wrapper")
        else:
            # Isolated automation broker: use direct Python path from environment variable
            python313_location = os.environ.get("PYTHON313_LOCATION", "/opt/phantom/usr/python313")
            py3 = os.path.join(python313_location, "bin", "python3")

            if not os.path.isfile(py3):
                return action_result.set_status(
                    phantom.APP_ERROR, f"Python executable not found at: {py3}"
                )

            cmd = [py3, slack_bot_filename, asset_id, app_version, app_id]
            self.save_progress(f"phenv not available, using direct Python path: {py3}")

        try:
            proc = subprocess.Popen(cmd)
            self._state["pid"] = proc.pid
            self.save_progress(f"Started SlackBot with pid: {proc.pid}")
        except Exception as e:
            return action_result.set_status(
                phantom.APP_ERROR,
                f"Failed to start SlackBot: {self._get_error_message_from_exception(e)}",
            )

        return action_result.set_status(
            phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_SLACKBOT_STARTED
        )

    def _remove_question_metadata(self, state_dir, qid):
        question_path = f"{state_dir}/{qid}_question.json"
        if not _is_safe_path(state_dir, question_path):
            self.debug_print(f"Refusing to remove invalid question metadata path: {question_path}")
            return
        try:
            os.remove(question_path)
        except FileNotFoundError:
            pass
        except Exception as e:
            self.debug_print(
                f"Unable to remove question metadata: {self._get_error_message_from_exception(e)}"
            )

    def _handle_ask_question(self, action_result, param, user, expected_user=None):
        config = self.get_config()
        local_data_state_dir = self.get_state_dir().rstrip("/")
        self._state["local_data_path"] = local_data_state_dir
        # Need to make sure the configured verification token is in the app state so the request_handler can use it to verify POST requests
        if (
            "token" not in self._state
            or self._state["token"] != config[consts.SLACK_JSON_VERIFICATION_TOKEN]
        ):
            self._verification_token = config[consts.SLACK_JSON_VERIFICATION_TOKEN]

        try:
            if self._verification_token:
                self._state["token"] = self.encrypt_state(self._verification_token, "verification")
        except Exception as e:
            self.debug_print(
                f"{consts.SLACK_ENCRYPTION_ERROR}: {self._get_error_message_from_exception(e)}"
            )
            return RetVal(
                action_result.set_status(phantom.APP_ERROR, consts.SLACK_ENCRYPTION_ERROR)
            )

        self.save_state(self._state)
        # The default permission of state file in Phantom v4.9 is 600. So when from rest handler method (handle_request) reads this state file,
        # the action fails with "permission denied" error message
        # Adding the data of state file to another temporary file to resolve this issue
        _save_app_state(self._state, self.get_asset_id(), self)
        question = param["question"]
        if len(question) > consts.SLACK_MESSAGE_LIMIT:
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR,
                    consts.SLACK_ERROR_QUESTION_TOO_LONG.format(limit=consts.SLACK_MESSAGE_LIMIT),
                )
            )
        qid = uuid.uuid4().hex

        answer_filename = f"{qid}.json"
        answer_path = f"{local_data_state_dir}/{answer_filename}"

        confirmation = param.get("confirmation", " ")
        if len(confirmation) > consts.SLACK_CONFIRMATION_LIMIT:
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR,
                    consts.SLACK_ERROR_CONFIRMATION_TOO_LONG.format(
                        limit=consts.SLACK_CONFIRMATION_LIMIT
                    ),
                )
            )

        path_json = {"qid": qid, "asset_id": str(self.get_asset_id()), "confirmation": confirmation}

        callback_id = json.dumps(path_json)
        if len(callback_id) > 255:
            path_json["confirmation"] = ""
            valid_length = 255 - len(json.dumps(path_json))
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR,
                    consts.SLACK_ERROR_LENGTH_LIMIT_EXCEEDED.format(
                        asset_length=len(self.get_asset_id()), valid_length=valid_length
                    ),
                )
            )

        self.save_progress(f"Asking question with ID: {qid}")

        answers = []
        given_answers = [x.strip().lower() for x in param.get("responses", "yes,no").split(",")]
        ordered_answers = []
        for answer in given_answers:
            if answer not in ordered_answers:
                ordered_answers.append(answer)
        given_answers = list(filter(None, ordered_answers))

        if not given_answers:
            given_answers = ["yes", "no"]

        for answer in given_answers:
            answer_json = {"name": answer, "text": answer, "value": answer, "type": "button"}
            answers.append(answer_json)

        answer_json = [
            {
                "text": question,
                "fallback": "Phantom cannot post questions on this channel.",
                "callback_id": callback_id,
                "color": "#422E61",
                "attachment_type": "default",
                "actions": answers,
            }
        ]
        params = {"channel": user, "attachments": json.dumps(answer_json), "as_user": True}

        if param.get("parent_message_ts"):
            params["thread_ts"] = param["parent_message_ts"]

        ret_val, resp_json = self._make_slack_rest_call(
            action_result, consts.SLACK_SEND_MESSAGE, params
        )
        if not ret_val:
            message = action_result.get_message()
            if message:
                error_message = f"{consts.SLACK_ERROR_ASKING_QUESTION}: {message}"
            else:
                error_message = consts.SLACK_ERROR_ASKING_QUESTION
            return action_result.set_status(phantom.APP_ERROR, error_message), None

        posted_channel = resp_json.get("channel")
        if not posted_channel:
            return action_result.set_status(
                phantom.APP_ERROR,
                f"{consts.SLACK_ERROR_ASKING_QUESTION}: Slack returned no channel ID",
            ), None

        question_path = f"{local_data_state_dir}/{qid}_question.json"
        if not _is_safe_path(local_data_state_dir, question_path):
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_INVALID_FILE_PATH
            ), None

        question_data = {
            "choices": given_answers,
            "channel": posted_channel,
            "user": expected_user,
        }
        try:
            with open(question_path, "w") as question_file:  # nosemgrep
                question_file.write(json.dumps(question_data))
        except Exception as e:
            self.debug_print(
                f"Unable to save question metadata: {self._get_error_message_from_exception(e)}"
            )
            return action_result.set_status(
                phantom.APP_ERROR, "Unable to save question metadata"
            ), None

        data = {"qid": qid, "answer_path": answer_path}
        return action_result.set_status(phantom.APP_SUCCESS), data

    def _ask_question_channel(self, param):
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        user = param["destination"]
        if user.startswith("@") or user.startswith("U"):
            # Don't want to send question to channels because then we would not know who was answering
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_UNABLE_TO_SEND_QUESTION_TO_USER
            )

        ret_val, resp_json = self._handle_ask_question(action_result, param, user)

        if phantom.is_fail(ret_val):
            return action_result.get_status()

        action_result.add_data(resp_json)
        return action_result.set_status(
            phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_ASKED_QUESTION
        )

    def _ask_question_channel_with_blocks(self, param):
        """Ask a question in a channel using Block Kit for the message body.

        Caller supplies a full Block Kit `blocks` JSON array (same format as `send message`).
        If the blocks already contain one or more `type: actions` blocks with buttons,
        each button's `action_id` becomes a valid response choice and SOAR tags the
        actions blocks with distinct IDs based on `soar_qid:<qid>:<asset_id>` so clicks route back
        through `handle_request`'s `block_actions` path. Only button elements are supported.
        If the blocks have no actions
        block, SOAR appends one built from the `responses` param (defaulting to yes/no).

        Returns a qid in `action_result.data.*.qid` for use with `get response`, matching
        the shape returned by `ask question channel`.
        """
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        destination = param["destination"]
        if destination.startswith("@") or destination.startswith("U"):
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_UNABLE_TO_SEND_QUESTION_TO_USER
            )

        blocks = param.get("blocks")
        if not blocks:
            return action_result.set_status(phantom.APP_ERROR, "'blocks' is required")
        try:
            block_list = json.loads(blocks)
        except (ValueError, TypeError) as e:
            return action_result.set_status(
                phantom.APP_ERROR,
                f"Invalid 'blocks' JSON: {self._get_error_message_from_exception(e)}",
            )
        if not isinstance(block_list, list) or not block_list:
            return action_result.set_status(
                phantom.APP_ERROR, "'blocks' must be a non-empty JSON array of Block Kit blocks"
            )

        actions_blocks = [
            b for b in block_list if isinstance(b, dict) and b.get("type") == "actions"
        ]
        choices = []
        if actions_blocks:
            for ab in actions_blocks:
                for el in ab.get("elements") or []:
                    if not isinstance(el, dict):
                        continue
                    if el.get("type") != "button":
                        return action_result.set_status(
                            phantom.APP_ERROR,
                            "Only button elements are supported in 'type: actions' blocks.",
                        )
                    aid = el.get("action_id")
                    if not aid or not isinstance(aid, str):
                        return action_result.set_status(
                            phantom.APP_ERROR,
                            "Every element in a 'type: actions' block must have an 'action_id' string so clicks can be validated.",
                        )
                    choices.append(aid)
            if not choices:
                return action_result.set_status(
                    phantom.APP_ERROR, "No clickable elements found inside the 'actions' block(s)"
                )
        else:
            given_answers = [x.strip() for x in param.get("responses", "yes,no").split(",")]
            ordered = []
            for ans in given_answers:
                if ans and ans not in ordered:
                    ordered.append(ans)
            if not ordered:
                ordered = ["yes", "no"]
            appended = {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "action_id": ans,
                        "text": {"type": "plain_text", "text": ans, "emoji": True},
                        "value": ans,
                    }
                    for ans in ordered
                ],
            }
            block_list.append(appended)
            actions_blocks = [appended]
            choices = list(ordered)

        config = self.get_config()
        local_data_state_dir = self.get_state_dir().rstrip("/")
        self._state["local_data_path"] = local_data_state_dir
        if "token" not in self._state or self._state.get("token") != config.get(
            consts.SLACK_JSON_VERIFICATION_TOKEN
        ):
            self._verification_token = config[consts.SLACK_JSON_VERIFICATION_TOKEN]
        try:
            if self._verification_token:
                self._state["token"] = self.encrypt_state(self._verification_token, "verification")
        except Exception as e:
            self.debug_print(
                f"{consts.SLACK_ENCRYPTION_ERROR}: {self._get_error_message_from_exception(e)}"
            )
            return action_result.set_status(phantom.APP_ERROR, consts.SLACK_ENCRYPTION_ERROR)
        self.save_state(self._state)
        _save_app_state(self._state, self.get_asset_id(), self)

        qid = uuid.uuid4().hex
        asset_id = str(self.get_asset_id())
        # Keep the existing ID for one row and give additional rows unique suffixes.
        block_id = f"soar_qid:{qid}:{asset_id}"
        for index, ab in enumerate(actions_blocks):
            ab["block_id"] = f"{block_id}:{index}" if index else block_id

        fallback = (
            param.get("question")
            or _derive_fallback_from_blocks(block_list)
            or "You have a question from Splunk SOAR"
        )
        slack_params = {
            "channel": destination,
            "blocks": json.dumps(block_list),
            "text": fallback,
        }
        if param.get("parent_message_ts"):
            slack_params["thread_ts"] = param["parent_message_ts"]
            if param.get("reply_broadcast") is not None:
                slack_params["reply_broadcast"] = bool(param.get("reply_broadcast"))

        question_path = f"{local_data_state_dir}/{qid}_question.json"
        if not _is_safe_path(local_data_state_dir, question_path):
            return action_result.set_status(phantom.APP_ERROR, consts.SLACK_ERROR_INVALID_FILE_PATH)
        replace_on_response = param.get("replace_on_response", True)
        if isinstance(replace_on_response, str):
            replace_on_response = replace_on_response.strip().lower() not in (
                "false",
                "0",
                "no",
                "off",
                "",
            )
        # A channel name resolves to an ID only after Slack accepts the post.
        question_data = {
            "choices": choices,
            "channel": destination if destination.startswith(("C", "G", "D")) else None,
            "block_actions": True,
            "replace_on_response": bool(replace_on_response),
        }
        try:
            with open(question_path, "w") as qf:  # nosemgrep
                qf.write(json.dumps(question_data))
        except Exception as e:
            self._remove_question_metadata(local_data_state_dir, qid)
            self.debug_print(
                f"Unable to save question metadata: {self._get_error_message_from_exception(e)}"
            )
            return action_result.set_status(phantom.APP_ERROR, "Unable to save question metadata")

        self.save_progress(f"Asking question with ID: {qid}")
        ret_val, resp_json = self._make_slack_rest_call(
            action_result, consts.SLACK_SEND_MESSAGE, slack_params
        )
        if not ret_val:
            self._remove_question_metadata(local_data_state_dir, qid)
            message = action_result.get_message()
            return action_result.set_status(
                phantom.APP_ERROR,
                f"{consts.SLACK_ERROR_ASKING_QUESTION}: {message}"
                if message
                else consts.SLACK_ERROR_ASKING_QUESTION,
            )

        posted_channel = resp_json.get("channel")
        if not posted_channel:
            self._remove_question_metadata(local_data_state_dir, qid)
            return action_result.set_status(
                phantom.APP_ERROR,
                f"{consts.SLACK_ERROR_ASKING_QUESTION}: Slack returned no channel ID",
            )

        # Replace the file atomically so a click cannot read partially updated metadata.
        # message_ts and blocks let `expire question channel with blocks` rebuild the message without the buttons
        question_data["channel"] = posted_channel
        question_data["message_ts"] = resp_json.get("ts")
        question_data["blocks"] = block_list
        updated_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=local_data_state_dir,
                prefix=f"{qid}_question_",
                suffix=".json",
                delete=False,
            ) as qf:
                updated_path = qf.name
                qf.write(json.dumps(question_data))
            os.chmod(updated_path, os.stat(question_path).st_mode & 0o777)
            os.replace(updated_path, question_path)
        except Exception as e:
            if updated_path:
                try:
                    os.remove(updated_path)
                except OSError:
                    pass
            self.debug_print(
                f"Unable to save question metadata: {self._get_error_message_from_exception(e)}"
            )
            return action_result.set_status(phantom.APP_ERROR, "Unable to save question metadata")

        answer_path = f"{local_data_state_dir}/{qid}.json"
        resp_json["qid"] = qid
        resp_json["answer_path"] = answer_path
        resp_json["message_ts"] = resp_json.get("ts")
        action_result.add_data(resp_json)
        return action_result.set_status(
            phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_ASKED_QUESTION
        )

    def _ask_question(self, param):
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        user = param["destination"]
        if user.startswith("#") or user.startswith("C"):
            # Don't want to send question to channels because then we would not know who was answering
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_UNABLE_TO_SEND_QUESTION_TO_CHANNEL
            )

        expected_user = user if user.startswith(("U", "W")) else None
        if expected_user is None and not user.startswith("D"):
            expected_user = self._get_user_id_from_name(action_result, user)
            if not expected_user:
                return action_result.get_status()

        ret_val, resp_json = self._handle_ask_question(action_result, param, user, expected_user)

        if phantom.is_fail(ret_val):
            return action_result.get_status()

        self.debug_print(f"resp json : {resp_json}")
        answer_path = resp_json.get("answer_path")
        qid = resp_json.get("qid")

        deadline = time.monotonic() + self._timeout * 60

        while True:
            try:
                with open(answer_path) as answer_file:
                    resp_json = json.load(answer_file)
            except FileNotFoundError:
                if time.monotonic() >= deadline:
                    action_result.set_summary({"response_received": False, "question_id": qid})
                    self._remove_question_metadata(os.path.dirname(answer_path), qid)
                    return action_result.set_status(
                        phantom.APP_SUCCESS, "Question timed out with no response"
                    )

                # Keep the configured polling cadence, but report progress during long
                # sleeps so actiond does not terminate the connector for IPC inactivity.
                next_poll = min(time.monotonic() + self._interval, deadline)
                while True:
                    remaining = next_poll - time.monotonic()
                    if remaining <= 0:
                        break
                    self.save_progress(f"Waiting for response to question with ID: {qid}")
                    time.sleep(min(consts.SLACK_QUESTION_PROGRESS_INTERVAL, remaining))
                continue
            except OSError as e:
                self.debug_print(
                    f"Unable to read question response: {self._get_error_message_from_exception(e)}"
                )
                return action_result.set_status(
                    phantom.APP_ERROR, "Unable to read question response"
                )
            except Exception:
                return action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_UNABLE_TO_PARSE_RESPONSE
                )

            break

        payload = resp_json.get("payloads")[0]
        action_result.add_data(payload)
        action_result.set_summary(
            {
                "response_received": True,
                "question_id": qid,
                "response": payload.get("actions", [{}])[0].get("value"),
            }
        )

        os.remove(answer_path)
        self._remove_question_metadata(os.path.dirname(answer_path), qid)

        return action_result.set_status(phantom.APP_SUCCESS)

    def _get_response(self, param):
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        qid = param["question_id"]
        allow_missing_response = param.get("allow_missing_response", False)
        if isinstance(allow_missing_response, str):
            allow_missing_response = allow_missing_response.strip().lower() not in (
                "false",
                "0",
                "no",
                "off",
                "",
            )
        state_dir = self.get_state_dir().rstrip("/")
        answer_path = f"{state_dir}/{qid}.json"
        self.debug_print(f"answer path : {answer_path}")
        if not _is_safe_path(state_dir, answer_path):
            return action_result.set_status(phantom.APP_ERROR, consts.SLACK_ERROR_INVALID_FILE_PATH)
        self.save_progress(f"Checking for response to question with ID: {qid}")

        try:
            answer_file = open(answer_path)
        except FileNotFoundError:
            # The answer file is only written once the question has been answered
            if allow_missing_response:
                # Only report pending while the question can still be answered; once its metadata is
                # gone (expired, timed out, or a wrong ID) no answer can arrive and a polling loop would never end
                action_result.set_summary({"response_received": False, "question_id": qid})
                if not self._is_question_pending(state_dir, qid):
                    return action_result.set_status(
                        phantom.APP_ERROR, consts.SLACK_ERROR_QUESTION_NOT_PENDING
                    )
                return action_result.set_status(
                    phantom.APP_SUCCESS, consts.SLACK_QUESTION_RESPONSE_PENDING
                )
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_QUESTION_RESPONSE_NOT_AVAILABLE
            )
        except Exception:
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_QUESTION_RESPONSE_NOT_AVAILABLE
            )

        try:
            resp_json = json.loads(answer_file.read())
            answer_file.close()
        except Exception:
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_UNABLE_TO_PARSE_RESPONSE
            )

        action_result.add_data(resp_json)
        payloads = resp_json.get("payloads") or [{}]
        actions = payloads[0].get("actions") or [{}]
        # block_actions clicks carry the answer in action_id; legacy attachment buttons use value
        answer_field = "action_id" if payloads[0].get("type") == "block_actions" else "value"
        action_result.set_summary(
            {
                "response_received": True,
                "question_id": qid,
                "response": actions[0].get(answer_field),
            }
        )
        self._remove_question_metadata(state_dir.rstrip("/"), qid)

        return action_result.set_status(phantom.APP_SUCCESS)

    def _is_question_pending(self, state_dir, qid):
        question_path = f"{state_dir}/{qid}_question.json"
        if not _is_safe_path(state_dir, question_path):
            return False
        try:
            with open(question_path) as qf:  # nosemgrep
                question_meta = json.loads(qf.read()) or {}
        except FileNotFoundError:
            return False
        except Exception as e:
            # Treat unreadable metadata as pending rather than failing a poll that may still get an answer
            self.debug_print(
                f"Unable to read question metadata: {self._get_error_message_from_exception(e)}"
            )
            return True
        return not question_meta.get("expired")

    def _lock_question_metadata(self, state_dir, qid, question_meta):
        """Mark the question expired and clear its choices so every click is rejected,
        while keeping channel, message_ts and blocks for a retry if chat.update fails."""
        question_path = f"{state_dir}/{qid}_question.json"
        locked_meta = dict(question_meta, choices=[], expired=True)
        locked_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=state_dir, prefix=f"{qid}_question_", suffix=".json", delete=False
            ) as qf:
                locked_path = qf.name
                qf.write(json.dumps(locked_meta))
            os.chmod(locked_path, os.stat(question_path).st_mode & 0o777)
            os.replace(locked_path, question_path)
        except Exception as e:
            if locked_path:
                try:
                    os.remove(locked_path)
                except OSError:
                    pass
            self.debug_print(
                f"Unable to lock question metadata: {self._get_error_message_from_exception(e)}"
            )
            return False
        return True

    def _expire_question(self, param):
        """Close out an unanswered `ask question channel with blocks` prompt.

        Locks the question metadata first (expired, no valid choices), so slack_bot rejects any
        click from then on, then edits the posted message in place the same way the click handler
        does: keep the original non-actions blocks, drop every actions block, and append a context
        block with `message`. If the original blocks can't be found, the whole message is replaced
        with `message`. The metadata is removed only once the message is updated, so a failed
        update can be retried. If the question was answered before it expired, nothing is changed.
        """
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        qid = param["question_id"]
        message = param.get("message") or consts.SLACK_DEFAULT_EXPIRE_MESSAGE
        state_dir = self.get_state_dir().rstrip("/")
        question_path = f"{state_dir}/{qid}_question.json"
        answer_path = f"{state_dir}/{qid}.json"
        if not _is_safe_path(state_dir, question_path) or not _is_safe_path(state_dir, answer_path):
            return action_result.set_status(phantom.APP_ERROR, consts.SLACK_ERROR_INVALID_FILE_PATH)

        question_meta = {}
        try:
            with open(question_path) as qf:  # nosemgrep
                question_meta = json.loads(qf.read()) or {}
        except FileNotFoundError:
            pass
        except Exception as e:
            self.debug_print(
                f"Unable to read question metadata: {self._get_error_message_from_exception(e)}"
            )

        # Questions from `ask question` / `ask question channel` use legacy attachment buttons,
        # which this action can't strip; leave their metadata alone so they stay answerable
        if question_meta and not question_meta.get("block_actions"):
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_EXPIRE_NOT_BLOCKS_QUESTION
            )

        # Require metadata for unanswered questions so a wrong QID cannot update an arbitrary
        # Slack message supplied through the destination/message_ts fallback.
        if not question_meta and not os.path.exists(answer_path):
            return action_result.set_status(phantom.APP_ERROR, consts.SLACK_ERROR_EXPIRE_NO_MESSAGE)

        # chat.update needs the channel ID, which the metadata has; the params are a fallback
        # for questions asked before message_ts was stored
        channel = question_meta.get("channel") or param.get("destination")
        message_ts = question_meta.get("message_ts") or param.get("message_ts")

        # Fail before removing the metadata so an unexpirable question isn't left with dead buttons
        if (not channel or not message_ts) and not os.path.exists(answer_path):
            if question_meta:
                return action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_EXPIRE_NO_MESSAGE_TS
                )
            return action_result.set_status(phantom.APP_ERROR, consts.SLACK_ERROR_EXPIRE_NO_MESSAGE)

        try:
            with _question_file_lock(state_dir, qid):
                if question_meta and not self._lock_question_metadata(
                    state_dir, qid, question_meta
                ):
                    return action_result.set_status(
                        phantom.APP_ERROR, consts.SLACK_ERROR_EXPIRE_METADATA_LOCK
                    )

                if os.path.exists(answer_path):
                    self._remove_question_metadata(state_dir, qid)
                    action_result.set_summary({"expired": False, "already_answered": True})
                    return action_result.set_status(
                        phantom.APP_SUCCESS, consts.SLACK_QUESTION_ALREADY_ANSWERED
                    )
        except Exception as e:
            self.debug_print(
                f"Unable to acquire question lock: {self._get_error_message_from_exception(e)}"
            )
            return action_result.set_status(
                phantom.APP_ERROR, consts.SLACK_ERROR_EXPIRE_METADATA_LOCK
            )

        original_blocks = question_meta.get("blocks")
        if not original_blocks:
            # conversations.replies returns the whole thread starting at the parent when message_ts
            # is a thread reply, so look for the matching ts instead of taking the first message
            ret_val, resp_json = self._paginator(
                action_result,
                consts.SLACK_THREADS_HISTORY,
                "messages",
                body={"channel": channel, "ts": message_ts},
                allow_empty=True,
            )
            if ret_val:
                original = next(
                    (m for m in resp_json.get("messages") or [] if m.get("ts") == message_ts), None
                )
                if original:
                    original_blocks = original.get("blocks")

        if original_blocks:
            new_blocks = [
                b for b in original_blocks if isinstance(b, dict) and b.get("type") != "actions"
            ]
            new_blocks.append(
                {"type": "context", "elements": [{"type": "mrkdwn", "text": message}]}
            )
        else:
            new_blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": message}}]

        body = {
            "channel": channel,
            "ts": message_ts,
            "blocks": json.dumps(new_blocks),
            "text": message,
        }
        ret_val, resp_json = self._make_slack_rest_call(
            action_result, consts.SLACK_UPDATE_MESSAGE, body
        )
        if not ret_val:
            # The locked metadata stays in place so a retry still has channel, message_ts and blocks
            error_message = action_result.get_message()
            return action_result.set_status(
                phantom.APP_ERROR,
                f"{consts.SLACK_ERROR_UPDATING_MESSAGE}: {error_message}"
                if error_message
                else consts.SLACK_ERROR_UPDATING_MESSAGE,
            )

        self._remove_question_metadata(state_dir, qid)
        action_result.add_data(resp_json)

        # A click validated just before the lock can still write its answer file
        if os.path.exists(answer_path):
            action_result.set_summary(
                {
                    "expired": False,
                    "already_answered": True,
                    "kept_original_blocks": bool(original_blocks),
                }
            )
            return action_result.set_status(
                phantom.APP_SUCCESS, consts.SLACK_QUESTION_ANSWERED_DURING_EXPIRE
            )

        action_result.set_summary(
            {
                "expired": True,
                "already_answered": False,
                "kept_original_blocks": bool(original_blocks),
            }
        )
        return action_result.set_status(
            phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_EXPIRED_QUESTION
        )

    def _get_history(self, param):
        self.save_progress(f"In action handler for: {self.get_action_identifier()}")
        action_result = self.add_action_result(phantom.ActionResult(dict(param)))

        channel_id = param.get("channel_id")
        message_ts = param.get("message_ts")

        self.debug_print(f"Executing Get History action for channel {channel_id}")
        # If user did not specify Channel ID
        if not channel_id:
            return action_result.set_status(phantom.APP_ERROR, consts.SLACK_ERROR_NO_CHANNEL_ID)
        # If user did not specify Message ts parameter
        elif not message_ts:
            # Check if Channel ID is in correct format
            if not channel_id.startswith("C"):
                return action_result.set_status(
                    phantom.APP_ERROR, consts.SLACK_ERROR_NOT_A_CHANNEL_ID
                )

            self.save_progress(f"Fetching messages from channel {channel_id}...")
            ret_val, resp_json = self._paginator(
                action_result,
                consts.SLACK_CONVERSATIONS_HISTORY,
                "messages",
                body={"channel": channel_id},
                allow_empty=True,
            )

            if not ret_val:
                message = action_result.get_message()
                if message:
                    error_message = f"{consts.SLACK_ERROR_FETCHING_CONVERSATION_HISTORY}: {message}"
                else:
                    error_message = consts.SLACK_ERROR_FETCHING_CONVERSATION_HISTORY
                return action_result.set_status(phantom.APP_ERROR, error_message)

            # Add threads for each received timestamp
            message_list = resp_json["messages"]
            message_timestamps = [message["ts"] for message in message_list]
            final_resp = {"messages": []}
            self.debug_print(message_timestamps)
            for timestamp in message_timestamps:
                self.save_progress(f"Fetching message history for {timestamp}...")
                ret_val, resp_json = self._paginator(
                    action_result,
                    consts.SLACK_THREADS_HISTORY,
                    "messages",
                    body={"channel": channel_id, "ts": timestamp},
                )

                if not ret_val:
                    message = action_result.get_message()
                    if message:
                        error_message = (
                            f"{consts.SLACK_ERROR_FETCHING_CONVERSATION_HISTORY}: {message}"
                        )
                    else:
                        error_message = consts.SLACK_ERROR_FETCHING_CONVERSATION_HISTORY
                    return action_result.set_status(phantom.APP_ERROR, error_message)

                final_resp["messages"] += resp_json["messages"]

            action_result.add_data(final_resp)
            action_result.set_summary({"num_messages": len(final_resp["messages"])})

        # If user specified bot Channel ID and Message ts (getting messages from specific thread)
        else:
            self.save_progress(f"Fetching message history for {message_ts}...")
            ret_val, resp_json = self._paginator(
                action_result,
                consts.SLACK_THREADS_HISTORY,
                "messages",
                body={"channel": channel_id, "ts": message_ts},
            )

            if not ret_val or not resp_json:
                error_message = consts.SLACK_ERROR_THREAD_NOT_FOUND
                return action_result.set_status(phantom.APP_ERROR, error_message)

            action_result.add_data(resp_json)
            action_result.set_summary({"num_messages": len(resp_json["messages"])})

        return action_result.set_status(
            phantom.APP_SUCCESS, consts.SLACK_SUCCESSFULLY_CONVERSATION_HISTORY_DATA_RETRIEVED
        )

    def handle_action(self, param):
        ret_val = None

        # Get the action that we are supposed to execute for this App Run
        action_id = self.get_action_identifier()

        self.debug_print(f"action_id: {self.get_action_identifier()}")

        if action_id == consts.ACTION_ID_TEST_CONNECTIVITY:
            ret_val = self._test_connectivity(param)
        elif action_id == consts.ACTION_ID_LIST_CHANNELS:
            ret_val = self._list_channels(param)
        elif action_id == consts.ACTION_ID_POST_MESSAGE:
            ret_val = self._send_message(param)
        elif action_id == consts.ACTION_ID_ADD_REACTION:
            ret_val = self._add_reaction(param)
        elif action_id == consts.ACTION_ID_ASK_QUESTION:
            ret_val = self._ask_question(param)
        elif action_id == consts.ACTION_ID_ASK_QUESTION_CHANNLE:
            ret_val = self._ask_question_channel(param)
        elif action_id == consts.ACTION_ID_ASK_QUESTION_CHANNEL_WITH_BLOCKS:
            ret_val = self._ask_question_channel_with_blocks(param)
        elif action_id == consts.ACTION_ID_GET_RESPONSE:
            ret_val = self._get_response(param)
        elif action_id == consts.ACTION_ID_UPLOAD_FILE:
            ret_val = self._upload_file(param)
        elif action_id == consts.ACTION_ID_LIST_USERS:
            ret_val = self._list_users(param)
        elif action_id == consts.ACTION_ID_GET_USER:
            ret_val = self._get_user(param)
        elif action_id == consts.ACTION_ID_STOP_BOT:
            ret_val = self._stop_bot(param)
        elif action_id == consts.ACTION_ID_ON_POLL:
            ret_val = self._on_poll(param)
        elif action_id == consts.ACTION_ID_CREATE_CHANNEL:
            ret_val = self._create_channel(param)
        elif action_id == consts.ACTION_ID_INVITE_USERS:
            ret_val = self._invite_users(param)
        elif action_id == consts.ACTION_ID_GET_HISTORY:
            ret_val = self._get_history(param)
        elif action_id == consts.ACTION_ID_EXPIRE_QUESTION:
            ret_val = self._expire_question(param)

        return ret_val


if __name__ == "__main__":
    # import pudb
    # pudb.set_trace()

    if len(sys.argv) < 2:
        print("No test json specified as input")
        sys.exit(0)

    with open(sys.argv[1]) as f:
        in_json = f.read()
        in_json = json.loads(in_json)
        print(json.dumps(in_json, indent=4))

        connector = SlackConnector()
        connector.print_progress_message = True
        ret_val = connector._handle_action(json.dumps(in_json), None)
        print(json.dumps(json.loads(ret_val), indent=4))

    sys.exit(0)
