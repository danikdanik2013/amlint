"""Every key Alertmanager reads, up to 0.35, and what it reads there where amlint checks that.

The keys are those of the Go structs that Alertmanager decodes its config into, strictly: a key that
isn't there is an error. No release since 0.24 has dropped one, so one list serves them all.
tests/differential/test_validation.py compares it with `amtool check-config`, place by place, and
looks for new keys in the binary.
"""

from typing import Dict

LATEST = "0.35"

# What amlint checks at a key: one of these, a mapping of keys ("*" is any other key), [x] for a
# list of x, (x,) for a list without empty entries, or None for a value it doesn't check.
TEXT, LABEL, MATCHER, FLAG, TIME = "text", "label", "matcher", "flag", "time"
ANY: Dict[str, object] = {"*": None}
LABELS: Dict[str, object] = {"*": TEXT}


class Lenient:
    """A mapping, or a list of them, where something else is fine or another check reports it."""

    def __init__(self, spec) -> None:
        self.spec = spec


def _keys(names: str, **known) -> Dict[str, object]:
    return {**dict.fromkeys(names.split()), **known}


_TLS = _keys("ca ca_file ca_ref cert cert_file cert_ref insecure_skip_verify key key_file key_ref "
             "max_version min_version server_name")
_HTTP = _keys(
    "bearer_token bearer_token_file enable_http2 follow_redirects no_proxy proxy_from_environment "
    "proxy_url",
    authorization=_keys("credentials credentials_file credentials_ref type"),
    basic_auth=_keys("password password_file password_ref username username_file username_ref"),
    http_headers={"*": _keys("files secrets values")},
    oauth2=_keys(
        "audience client_certificate_key client_certificate_key_file client_certificate_key_id "
        "client_certificate_key_ref client_id client_secret client_secret_file client_secret_ref "
        "grant_type iss no_proxy proxy_from_environment proxy_url scopes signature_algorithm "
        "token_url",
        claims=ANY, endpoint_params=ANY, proxy_connect_header=ANY, tls_config=_TLS),
    proxy_connect_header=ANY,
    tls_config=_TLS)


def _integration(names: str, **known) -> tuple:
    return (_keys(names, send_resolved=FLAG, http_config=_HTTP, **known),)


_FIELDS = [_keys("short title value")]
_TEMPLATE = Lenient(_keys("enable_update template"))  # or the template itself
_EMAIL = _keys(
    "auth_identity auth_password auth_password_file auth_secret auth_secret_file auth_username "
    "force_implicit_tls from hello html require_tls smarthost text to",
    headers=ANY, send_resolved=FLAG, threading=_keys("enabled thread_by_date"), tls_config=_TLS)

RECEIVER: Dict[str, object] = _keys(
    "labels",
    name=TEXT,
    discord_configs=_integration(
        "avatar_url content message title username webhook_url webhook_url_file"),
    email_configs=(_EMAIL,),
    incidentio_configs=_integration(
        "alert_source_token alert_source_token_file max_alerts metadata timeout url url_file"),
    jira_configs=_integration(
        "api_type api_url issue_type labels priority project reopen_duration reopen_transition "
        "resolve_transition wont_fix_resolution",
        description=_TEMPLATE, fields=ANY, summary=_TEMPLATE),
    mattermost_configs=_integration(
        "author_icon author_link author_name channel color fallback footer footer_icon icon_emoji "
        "icon_url image_url pretext text thumb_url title title_link type username webhook_url "
        "webhook_url_file",
        attachments=[_keys(
            "author_icon author_link author_name color fallback footer footer_icon image_url "
            "pretext text thumb_url title title_link", fields=_FIELDS)],
        fields=_FIELDS,
        priority=_keys("persistent_notifications priority requested_ack"),
        props=_keys("card")),
    msteams_configs=_integration("summary text title webhook_url webhook_url_file"),
    msteamsv2_configs=_integration("text title webhook_url webhook_url_file"),
    opsgenie_configs=_integration(
        "actions api_key api_key_file api_url description entity message note priority source tags "
        "update_alerts",
        details=ANY, responders=[_keys("id name type username")]),
    pagerduty_configs=_integration(
        "class client client_url component description group routing_key routing_key_file "
        "service_key service_key_file severity source timeout url",
        details=ANY, images=[_keys("alt href src")], links=[_keys("href text")]),
    pushover_configs=_integration(
        "device expire html message monospace priority retry sound title token token_file ttl url "
        "url_title user_key user_key_file"),
    rocketchat_configs=_integration(
        "api_url channel color emoji icon_url image_url link_names message_text short_fields text "
        "thumb_url title title_link token token_file token_id token_id_file",
        actions=[_keys("text type url")], fields=_FIELDS),
    slack_configs=_integration(
        "api_url api_url_file app_token app_token_file app_url callback_id channel color fallback "
        "footer icon_emoji icon_url image_url link_names message_text mrkdwn_in "
        "post_updates_to_thread pretext short_fields text thumb_url timeout title title_link "
        "update_message username",
        actions=[_keys("name style text type url value",
                       confirm=_keys("dismiss_text ok_text text title"))],
        fields=_FIELDS),
    sns_configs=_integration(
        "api_url message phone_number subject target_arn topic_arn use_aws_http_client",
        attributes=ANY,
        sigv4=_keys("access_key external_id profile region role_arn secret_key service_name "
                    "session_name tags use_fips_sts_endpoint")),
    telegram_configs=_integration(
        "api_url bot_token bot_token_file chat_id chat_id_file disable_notifications message "
        "message_thread_id parse_mode timeout"),
    victorops_configs=_integration(
        "api_key api_key_file api_url entity_display_name message_type monitoring_tool routing_key "
        "state_message", custom_fields=ANY),
    webex_configs=_integration("api_url message room_id"),
    webhook_configs=_integration("max_alerts payload timeout url url_file"),
    wechat_configs=_integration(
        "agent_id api_secret api_secret_file api_url corp_id message message_type to_party to_tag "
        "to_user"))

GLOBAL = _keys(
    "jira_api_url mattermost_webhook_url mattermost_webhook_url_file opsgenie_api_key "
    "opsgenie_api_key_file opsgenie_api_url pagerduty_url rocketchat_api_url rocketchat_token "
    "rocketchat_token_file rocketchat_token_id rocketchat_token_id_file slack_api_url "
    "slack_api_url_file slack_app_token slack_app_token_file slack_app_url smtp_auth_identity "
    "smtp_auth_password smtp_auth_password_file smtp_auth_secret smtp_auth_secret_file "
    "smtp_auth_username smtp_force_implicit_tls smtp_from smtp_hello smtp_require_tls "
    "smtp_smarthost telegram_api_url telegram_bot_token telegram_bot_token_file victorops_api_key "
    "victorops_api_key_file victorops_api_url webex_api_url wechat_api_corp_id wechat_api_secret "
    "wechat_api_secret_file wechat_api_url",
    http_config=_HTTP, resolve_timeout=TIME, smtp_tls_config=_TLS)

ROUTE = _keys(
    "labels", receiver=TEXT, group_by=[LABEL], group_wait=TIME, group_interval=TIME,
    repeat_interval=TIME, matchers=[MATCHER], match=LABELS, match_re=LABELS,
    mute_time_intervals=[TEXT], active_time_intervals=[TEXT])
ROUTE["continue"] = FLAG
ROUTE["routes"] = (ROUTE,)

INHIBIT_RULE = _keys(
    "name", equal=[LABEL], source_matchers=[MATCHER], target_matchers=[MATCHER],
    source_match=LABELS, source_match_re=LABELS, target_match=LABELS, target_match_re=LABELS)

# bad-time-interval reports values it can't read
_INTERVALS = [_keys("", name=TEXT, time_intervals=Lenient([Lenient(_keys(
    "days_of_month location months weekdays years",
    times=Lenient([Lenient(_keys("end_time start_time"))])))]))]

CONFIG: Dict[str, object] = _keys(
    "", route=ROUTE, receivers=[RECEIVER], inhibit_rules=[INHIBIT_RULE], templates=[TEXT],
    time_intervals=_INTERVALS, mute_time_intervals=_INTERVALS,
    event_recorder=_keys(
        "",
        file_outputs=[_keys("name path")],
        kafka_outputs=[_keys("acks brokers buffer_size client_id compression format name topic",
                             tls_config=_TLS)],
        stdout_outputs=[_keys("name")],
        webhook_outputs=[_keys(
            "batch batch_flush_interval batch_max_bytes batch_max_events max_retries name "
            "retry_backoff timeout url workers", http_config=_HTTP)]),
    tracing=_keys("client_type compression endpoint insecure sampling_fraction timeout",
                  headers=ANY, tls_config=_TLS))
CONFIG["global"] = GLOBAL
