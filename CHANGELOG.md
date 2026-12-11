# Changelog

## 26.12

* Webhooks to addresses that are not public (e.g. private, link-local or shared
  carrier) or that belong to the stack itself are no longer delivered, whoever
  owns the subscription, unless the host is listed in the new
  `http_callback_allowed_hosts` option.
* Creating or editing a subscription (`/subscriptions` and
  `/users/me/subscriptions`) now answers 400 when its http callback URL's host
  is `localhost` or an IP address that is not public and not listed; other host
  names are checked only at delivery.
* New `http_callback_allowed_hosts` option: IP addresses, CIDR ranges and exact
  host names that http callbacks may reach although they are not public
  addresses.
* New endpoint `GET /1.0/metrics`: Prometheus metrics, without authentication.
  It is served by the `metrics` plugin, disabled by default; enable it with
  `enabled_plugins: {metrics: true}`.
* Android push notifications are now always sent with the FCM HTTP v1 API,
  including through the push proxy (`mobile_fcm_notification_end_point`).
  The legacy FCM API and the `pyfcm` dependency are no longer used.
* The `fcm_api_key` mobile external auth setting is no longer supported: Google
  shut down the legacy FCM API it was used with. Use `fcm_service_account_info`
  instead.

## 26.11

* The deprecated bus consumer methods `subscribe_to_event_names` and
  `unsubscribe_from_event_names` have been removed. Plugins must use
  `subscribe` and `unsubscribe` instead.

## 26.09

* Requests to wazo-auth now default to `localhost:80`, through nginx.

## 26.08

* New `rest_api.min_threads` option: threads kept ready at all times.
  `max_threads` is now a ceiling the pool grows to under load, not a fixed
  thread count.

## 26.02

* `PATCH` request bodies to endpoints accepting JSON payload are systematically parsed as JSON, with or without a proper `Content-Type` header;
* `PATCH` requests to endpoints accepting JSON payload and which are missing a body now return a `400` status response;
  previously those invalid requests could be treated as valid when Content-Type was missing and bodies were not parsed;

## 25.17

* The following push notifications see a breaking change in behavior;
  they are now "data-only" notifications for android applications (FCM) and "hybrid" notifications for iOS applications (APNS):
  * `voicemailReceived`
  * `messageReceived`
  * `missedCall`

## 25.12

* new wazo-bus events for subscription lifecycle:
  * `webhookd_subscription_created`
  * `webhookd_subscription_updated`
  * `webhookd_subscription_deleted`
  * `webhookd_user_subscription_created`
  * `webhookd_user_subscription_updated`
  * `webhookd_user_subscription_deleted`

## 24.11

* New attribute for mobile push notification `incomingCall`:

  * `mobile_wakeup_timestamp`

* New attribute for all mobile push notifications:

  * `notification_timestamp`

## 23.14

* New resource added to allow for sending push notifications for mobile

  * POST `/1.0/mobile/notifications`

## 21.13

* The `/config` endpoint is now restricted to the master tenant
* The `master_tenant` property has been added to the `/status` endpoint

## 21.02

* New endpoint to update configuration of `wazo-webhookd`:

  * `PATCH /config`
    * Only the `debug` attribute may be modified.

## 20.08

* Deprecate SSL configuration

## 18.12

* The body of endpoint `GET /status` has been added a new subkey `status`.


## 18.01

* New attribute for subscriptions:

  * `metadata`

* The following resources accept a new `search_metadata` query parameter:

  * GET `/1.0/subscriptions`
  * GET `/1.0/users/me/subscriptions`


## 17.14

* New resources to manage webhooks as a user:

  * GET `/1.0/users/me/subscriptions`
  * POST `/1.0/users/me/subscriptions`
  * GET `/1.0/users/me/subscriptions/<uuid>`
  * PUT `/1.0/users/me/subscriptions/<uuid>`
  * DELETE `/1.0/users/me/subscriptions/<uuid>`

* New options for subscriptions:

  * `events_wazo_uuid`

* New default value for config options for subscriptions with service `http`:

  * `body` defaults to the JSON-encoded form of `event[data]`. When the default value is used, `content-type` is set to `application/json`.


## 17.13

* New options for subscriptions:

  * `events_user_uuid`


## 17.12

* New config options for subscriptions with service `http`:

  * `verify_certificate`
  * `content_type`

* The config option `body` for subscriptions with service `http` now accept template values.
* A new API for checking the status of the daemon:

  * GET `/1.0/status`

* A new API for getting the available services:

  * GET `/1.0/subscriptions/services`

## 17.11

* New resources to manage webhook subscriptions

  * GET `/1.0/subscriptions`
  * POST `/1.0/subscriptions`
  * GET `/1.0/subscriptions/<uuid>`
  * PUT `/1.0/subscriptions/<uuid>`
  * DELETE `/1.0/subscriptions/<uuid>`


## 17.09

* A new resource has been added to fetch the current configuration of wazo-webhookd
