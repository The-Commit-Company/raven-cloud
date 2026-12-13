# Raven Cloud

A Push Notification Relay Server for [Raven](https://github.com/The-Commit-Company/raven) - built on the Frappe Framework.

## Overview

Raven Cloud acts as a centralized relay server that handles push notifications for multiple Raven instances. It uses Firebase Cloud Messaging (FCM) internally to deliver notifications to web and mobile clients.

Eventually, Raven Cloud can be extended for other features like Typesense search, Video calling and Raven's Marketplace.

## Frappe Cloud sites

A Raven site on Frappe Cloud sets push notifications up without keys from its owner. The site gets a 5-minute token from Frappe Cloud that names its team and the hostnames the team serves. The site sends the token and its hostname to `raven_cloud.api.frappe_cloud.exchange_frappe_cloud_token`. Raven Cloud verifies the token against Frappe Cloud's public keys and registers the hostname for the site's own user, for example `acme.frappe.cloud@team-0042.frappe-cloud.invalid`. It returns that user's API keys and the push settings. Each site gets its own keys, so a site cannot use another site of its team.

Only the account that registered a site can send to it or change its device tokens. A System Manager can use any site. A Raven Cloud User reads only the rows of the sites it owns, whoever wrote them. Frappe Cloud vouches for its hostnames, so when another account registered a hostname first, the site's user takes the site over and the old account's device tokens are removed.

To trust Frappe Cloud, set its issuer URL in the site config:

```bash
bench --site <site> set-config frappe_cloud_issuer <frappe-cloud-url>
```

Raven Cloud refuses a token when its audience is not this site's URL, when it is expired or is not a `team-identity` token, or when it does not list the site's hostname. Set `host_name` on Raven Cloud, so its URL matches the audience that sites use. Frappe Cloud manages the keys of these users, so `generate_api_keys` refuses them. To rotate a site's keys, clear the API key on its user. The site gets new keys when Raven Cloud refuses the old ones. To cut a whole team off, open one of its sites in RC Site and click **Disable Frappe Cloud Team**. This disables the team's user and the user of each site. Raven Cloud then refuses keys to every site of the team, also to sites that register later.

### Sites that still use a team key

Earlier, every site of a team shared one key. The patch `give_each_frappe_cloud_site_its_own_user` moves each such site to its own user. The team key keeps working for a site until the site gets its own keys, so no notification is lost:

1. Raven calls `sync_invalid_tokens` once a day. Raven Cloud refuses the team key there, and only there.
2. Raven gets the site's own keys when its keys are refused. The device tokens of the site stay.
3. Raven Cloud revokes a team key when the last site of the team has its own keys. The daily job `revoke_expired_team_keys` revokes the team keys that are left 7 days after the patch.

## License

AGPL-3.0
