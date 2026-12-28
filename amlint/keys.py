"""Every key Alertmanager reads, up to 0.35, and what it reads there where amlint checks that.

The keys are those of the Go structs that Alertmanager decodes its config into, strictly: a key that
isn't there is an error. No release since 0.24 has dropped one, so one list serves them all.
A key written as `key@29` came with 0.29. tests/differential/test_validation.py compares all this
with `amtool check-config`, place by place, and looks for new keys in the binary.
"""

from typing import Dict

# What amlint checks at a key: one of these, a mapping of keys ("*" is any other key), [x] for a
# list of x, (x,) for a list without empty entries, or None for a value it doesn't check.
TEXT, LABEL, MATCHER, FLAG, TIME = "text", "label", "matcher", "flag", "time"
ANY: Dict[str, object] = {"*": None}
LABELS: Dict[str, object] = {"*": TEXT}


class Lenient:
    """A mapping, or a list of them, where something else is fine or another check reports it."""

    def __init__(self, spec) -> None:
        self.spec = spec


class Keys(dict):
    """The keys of a mapping, each with what amlint checks there."""
    since: Dict[str, int]  # key -> the minor version it came with, when it wasn't in 0.24


def _keys(names: str, **known) -> Keys:
    pairs = [name.partition("@") for name in names.split()]
    keys = Keys({**{name: None for name, _, _ in pairs}, **known})
    keys.since = {name: int(since) for name, _, since in pairs if since}
    return keys


_TLS = _keys("ca@26 ca_file ca_ref@28 cert@26 cert_file cert_ref@28 insecure_skip_verify key@26 "
             "key_file key_ref@28 max_version@25 min_version@25 server_name")
_HTTP = _keys(
    "bearer_token bearer_token_file enable_http2@25 follow_redirects no_proxy@26 "
    "proxy_from_environment@26 proxy_url http_headers@28 proxy_connect_header@26",
    authorization=_keys("credentials credentials_file credentials_ref@28 type"),
    basic_auth=_keys("password password_file password_ref@28 username username_file@27 "
                     "username_ref@28"),
    http_headers={"*": _keys("files secrets values")},
    oauth2=_keys(
        "audience@30 client_certificate_key@30 client_certificate_key_file@30 "
        "client_certificate_key_id@30 client_certificate_key_ref@30 client_id client_secret "
        "client_secret_file client_secret_ref@28 grant_type@30 iss@30 no_proxy@26 "
        "proxy_from_environment@26 proxy_url@25 scopes signature_algorithm@30 token_url "
        "claims@30 proxy_connect_header@26",
        claims=ANY, endpoint_params=ANY, proxy_connect_header=ANY, tls_config=_TLS),
    proxy_connect_header=ANY,
    tls_config=_TLS)


def _integration(names: str, **known) -> tuple:
    return (_keys(names, send_resolved=FLAG, http_config=_HTTP, **known),)


_FIELDS = [_keys("short title value")]
_TEMPLATE = Lenient(_keys("enable_update@30 template@30"))  # or the template itself
_EMAIL = _keys(
    "auth_identity auth_password auth_password_file@25 auth_secret auth_secret_file@31 "
    "auth_username force_implicit_tls@31 from hello html require_tls smarthost text threading@30 "
    "to",
    headers=ANY, send_resolved=FLAG, threading=_keys("enabled thread_by_date"), tls_config=_TLS)

RECEIVER = _keys(
    "discord_configs@25 incidentio_configs@29 jira_configs@28 labels@33 mattermost_configs@30 "
    "msteams_configs@26 msteamsv2_configs@28 rocketchat_configs@28 webex_configs@25",
    name=TEXT,
    discord_configs=_integration(
        "avatar_url@28 content@28 message title username@28 webhook_url webhook_url_file@27"),
    email_configs=(_EMAIL,),
    incidentio_configs=_integration(
        "alert_source_token alert_source_token_file max_alerts metadata@35 timeout url url_file"),
    jira_configs=_integration(
        "api_type@29 api_url issue_type labels priority project reopen_duration "
        "reopen_transition resolve_transition wont_fix_resolution",
        description=_TEMPLATE, fields=ANY, summary=_TEMPLATE),
    mattermost_configs=_integration(
        "author_icon@32 author_link@32 author_name@32 channel color@32 fallback@32 footer@32 "
        "footer_icon@32 icon_emoji icon_url image_url@32 pretext@32 text thumb_url@32 title@32 "
        "title_link@32 type username webhook_url webhook_url_file fields@32",
        attachments=[_keys(
            "author_icon author_link author_name color fallback footer footer_icon image_url "
            "pretext text thumb_url title title_link", fields=_FIELDS)],
        fields=_FIELDS,
        priority=_keys("persistent_notifications priority requested_ack"),
        props=_keys("card")),
    msteams_configs=_integration("summary@27 text title webhook_url webhook_url_file@27"),
    msteamsv2_configs=_integration("text title webhook_url webhook_url_file"),
    opsgenie_configs=_integration(
        "actions api_key api_key_file api_url description entity message note priority source "
        "tags update_alerts",
        details=ANY, responders=[_keys("id name type username")]),
    pagerduty_configs=_integration(
        "class client client_url component description group routing_key routing_key_file@25 "
        "service_key service_key_file@25 severity source@25 timeout@30 url",
        details=ANY, images=[_keys("alt href src")], links=[_keys("href text")]),
    pushover_configs=_integration(
        "device@26 expire html message monospace@29 priority retry sound title token "
        "token_file@26 ttl@27 url url_title user_key user_key_file@26"),
    rocketchat_configs=_integration(
        "api_url channel color emoji icon_url image_url link_names message_text@35 short_fields "
        "text thumb_url title title_link token token_file token_id token_id_file",
        actions=[_keys("text type url")], fields=_FIELDS),
    slack_configs=_integration(
        "api_url api_url_file app_token@30 app_token_file@30 app_url@30 callback_id channel "
        "color fallback footer icon_emoji icon_url image_url link_names message_text@31 "
        "mrkdwn_in post_updates_to_thread@35 pretext short_fields text thumb_url timeout@30 "
        "title title_link update_message@32 username",
        actions=[_keys("name style text type url value",
                       confirm=_keys("dismiss_text ok_text text title"))],
        fields=_FIELDS),
    sns_configs=_integration(
        "api_url message phone_number subject target_arn topic_arn use_aws_http_client@33",
        attributes=ANY,
        sigv4=_keys("access_key external_id@31 profile region role_arn secret_key "
                    "service_name@29 session_name@35 tags@35 use_fips_sts_endpoint@29")),
    telegram_configs=_integration(
        "api_url bot_token bot_token_file@26 chat_id chat_id_file@31 disable_notifications "
        "message message_thread_id@28 parse_mode timeout@35"),
    victorops_configs=_integration(
        "api_key api_key_file api_url entity_display_name message_type monitoring_tool "
        "routing_key state_message", custom_fields=ANY),
    webex_configs=_integration("api_url message room_id"),
    webhook_configs=_integration("max_alerts payload@32 timeout@28 url url_file@26"),
    wechat_configs=_integration(
        "agent_id api_secret api_secret_file@31 api_url corp_id message message_type to_party "
        "to_tag to_user"))

GLOBAL = _keys(
    "jira_api_url@28 mattermost_webhook_url@32 mattermost_webhook_url_file@32 opsgenie_api_key "
    "opsgenie_api_key_file opsgenie_api_url pagerduty_url rocketchat_api_url@28 "
    "rocketchat_token@28 rocketchat_token_file@28 rocketchat_token_id@28 "
    "rocketchat_token_id_file@28 slack_api_url slack_api_url_file slack_app_token@30 "
    "slack_app_token_file@30 slack_app_url@30 smtp_auth_identity smtp_auth_password "
    "smtp_auth_password_file@25 smtp_auth_secret smtp_auth_secret_file@31 smtp_auth_username "
    "smtp_force_implicit_tls@31 smtp_from smtp_hello smtp_require_tls smtp_smarthost "
    "telegram_api_url telegram_bot_token@31 telegram_bot_token_file@31 victorops_api_key "
    "victorops_api_key_file@25 victorops_api_url webex_api_url@25 wechat_api_corp_id "
    "wechat_api_secret wechat_api_secret_file@31 wechat_api_url",
    http_config=_HTTP, resolve_timeout=TIME, smtp_tls_config=_TLS)

ROUTE = _keys(
    "labels@34", receiver=TEXT, group_by=[LABEL], group_wait=TIME, group_interval=TIME,
    repeat_interval=TIME, matchers=[MATCHER], match=LABELS, match_re=LABELS,
    mute_time_intervals=[TEXT], active_time_intervals=[TEXT])
ROUTE["continue"] = FLAG
ROUTE["routes"] = (ROUTE,)

INHIBIT_RULE = _keys(
    "name@30", equal=[LABEL], source_matchers=[MATCHER], target_matchers=[MATCHER],
    source_match=LABELS, source_match_re=LABELS, target_match=LABELS, target_match_re=LABELS)

# bad-time-interval reports values it can't read
_INTERVALS = [_keys("", name=TEXT, time_intervals=Lenient([Lenient(_keys(
    "days_of_month location@25 months weekdays years",
    times=Lenient([Lenient(_keys("end_time start_time"))])))]))]

CONFIG = _keys(
    "event_recorder@33 "
    "tracing@30", route=ROUTE, receivers=[RECEIVER], inhibit_rules=[INHIBIT_RULE], templates=[TEXT],
    time_intervals=_INTERVALS, mute_time_intervals=_INTERVALS,
    event_recorder=_keys(
        "stdout_outputs@34",
        file_outputs=[_keys("name@35 path")],
        kafka_outputs=[_keys("acks brokers buffer_size client_id compression format name@35 "
                             "topic",
                             tls_config=_TLS)],
        stdout_outputs=[_keys("name@35")],
        webhook_outputs=[_keys(
            "batch@34 batch_flush_interval@34 batch_max_bytes@34 batch_max_events@34 max_retries "
            "name@35 retry_backoff timeout url workers", http_config=_HTTP)]),
    tracing=_keys("client_type compression endpoint insecure sampling_fraction timeout",
                  headers=ANY, tls_config=_TLS))
CONFIG["global"] = GLOBAL
