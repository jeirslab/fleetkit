# Tailnets

- [The managed tailnet](#the-managed-tailnet): a Tailscale tailnet's policy file, machine tags and
  split DNS, declared in the model and applied by the stack `<estate>-tailnet`.
- [Tailnet client versions](#tailnet-client-versions): `fleetkit tailnet versions`.

## The managed tailnet

A tailnet of `kind = "tailscale"` that sets `oauthClient` is managed. `lib.pulumi.fromModel { estate;
tailnet = true; }` then adds the stack `<estate>-tailnet` (provider `tailscale/tailscale` 0.30.0); it
adds nothing for an estate without one. An estate has at most one. Headscale tailnets are not
managed: the provider speaks to Tailscale's API only.

```nix
fleet.estates.lab.tailnets.main = {
  kind = "tailscale";
  suffix = "example.ts.net";
  apiKeyRef = "sops:lab/net#tailscale/api_key";
  oauthClient = {                       # scopes: policy_file dns devices:core
    idRef = "sops:lab/net#tailscale/client_id";
    secretRef = "sops:lab/net#tailscale/client_secret";
  };
  policy = {
    tagOwners."tag:server" = [ "autogroup:admin" ];
    acls = [ { action = "accept"; src = [ "*" ]; dst = [ "*:*" ]; } ];
  };
  machineTags.web-1 = [ "tag:server" ];
  dns.splitNameservers."lab.example.org" = [ "192.0.2.53" ];
};
```

| Option | Resource | |
|---|---|---|
| `policy` | `tailscale_acl` | sections `tagOwners`, `groups`, `acls`, `grants`, `ssh`, `nodeAttrs`, `tests`; `extra` for any other top-level key. The **whole** file: a rule not in the model is gone after an apply. Tailscale validates it, and runs `tests`, at preview |
| `machineTags.<machine>` | `tailscale_device_tags` | **all** of the machine's tags; the device id is looked up by name at deploy |
| `dns.splitNameservers.<domain>` | `tailscale_dns_split_nameservers` | only the listed domains are managed |

Things to know:

- **Adopt before the first deploy.** `fleetkit adopt` imports the policy and the split DNS domains by
  ids the model gives; a machine's tags need its node id (`--id`). The provider refuses to create a policy over
  one that is not Tailscale's default.
- An update of the policy is not conditional: the provider sends no `If-Match`, so an edit made in the
  console after the last refresh is overwritten. The stack is the only writer.
- The provider compares the policy as text with its whitespace normalised, so comments and the order of
  keys count. A policy written by hand therefore shows as an update when it is adopted, even when its content
  equals the model's: check that it does, then adopt it with `--accept-update policy`. That writes the
  rendered text (without the comments), and from then on only a real change shows.
- Dropping `policy` leaves the file in the tailnet. Dropping a machine from `machineTags` removes its
  tags, and dropping a domain removes its split DNS.
- Tagging a machine that a person owns makes the tag its owner. The OAuth client can only give tags it
  has, or tags those own.

## Tailnet client versions

`fleetkit tailnet versions` lists the Tailscale client version of every node of the tailnets named in
the repository's `fleetkit.toml`, by asking the control servers (no login to the nodes).

```
fleetkit tailnet versions [--format table|markdown|json] [--summary-file F] [--json-file F]
                          [--only NAME] [--fleet-host H ...]
                          [--fail-on-stale-fleet] [--set-auto-update-default]
```

- Exit 0 whatever the report says. `--fail-on-stale-fleet` exits 1 when a NixOS host of the fleet is
  behind. `--summary-file` appends the Markdown report (`$GITHUB_STEP_SUMMARY`).
- "Latest" is the tailscale of a package flake (`[tailnets_latest]`: `repo`, `ref`, `paths`; first
  existing of `pkgs/tailscale/version.json`, `source.json`, read from GitHub raw). Upstream's latest
  release is shown beside it.
- A fleet NixOS host is a node whose short name is a `nixosConfigurations` name, or its last part
  (`homelab-lan-dumpy` is `dumpy`). `--fleet-host` replaces the `nix eval` of the flake.
- `kind = "tailscale"`: `GET /api/v2/tailnet/-/devices?fields=all` (`clientVersion`, `os`) and
  `GET /api/v2/tailnet/-/settings` (`devicesAutoUpdatesOn`, the tailnet-wide default; the API has no
  per-device setting). `--set-auto-update-default` sends `PATCH /api/v2/tailnet/-/settings
  {"devicesAutoUpdatesOn": true}` when it is off. NixOS hosts cannot self-update; they move with the
  input bump and a deploy.
- `kind = "headscale"`: `GET /api/v1/node`. Headscale (checked v0.28) does not return the client
  version, so its nodes show `unknown` and are never stale; a server that sends `hostinfo.IPNVersion`
  or `clientVersion` is read.

```toml
secrets_root = "../fleet-secrets"        # FLEETKIT_SECRETS_ROOT overrides

[[tailnets]]
name = "homelab"
kind = "tailscale"
secret = { env = "TAILSCALE_API_KEY", file = "site/homelab-lan/generated.yaml", key = "integrations/tailscale/api_key" }

[[tailnets]]
name = "xgcs"
kind = "headscale"
url = "https://vpn.xgcs.xyz"
secret = { env = "HEADSCALE_VPN_API_KEY", file = "xgcs/secrets/integrations.yaml", key = "integrations/headscale/vpn/api_key" }
```

The key is the environment variable when it is set, else `sops -d --extract` of the file under
`secrets_root` (else the repository). It is never printed.
