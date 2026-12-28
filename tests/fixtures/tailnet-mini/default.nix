# Minimal fleet data for tests/tailnet.sh: the estate "ts" manages its Tailscale
# tailnet (policy, one machine's tags, two split-DNS domains); "plain" has a
# tailnet with nothing declared about it. Generic names only.
_: {
  fleet.estates =
    let
      secrets = {
        backend = "sops";
        files.net = {
          path = "secrets/net.yaml";
          keys = [
            "tailscale/api_key"
            "tailscale/client_id"
            "tailscale/client_secret"
          ];
        };
      };
    in
    {
      ts = {
        owner = "Ts";
        environments.prod.branch = "main";
        inherit secrets;
        tailnets.main = {
          kind = "tailscale";
          suffix = "example.ts.net";
          apiKeyRef = "sops:ts/net#tailscale/api_key";
          oauthClient = {
            idRef = "sops:ts/net#tailscale/client_id";
            secretRef = "sops:ts/net#tailscale/client_secret";
          };
          policy = {
            tagOwners."tag:server" = [ "autogroup:admin" ];
            acls = [
              {
                action = "accept";
                src = [ "*" ];
                dst = [ "*:*" ];
              }
            ];
            # Estate text, not an expression of either engine.
            extra.postures."posture:x" = [ "custom:v == '\${a}'" ];
          };
          machineTags.web-1 = [ "tag:server" ];
          dns.splitNameservers = {
            "lab.example.org" = [ "192.0.2.53" ];
            "six.example.org" = [ "2001:db8::53" ];
          };
        };
      };
      plain = {
        owner = "Plain";
        environments.prod.branch = "main";
        inherit secrets;
        tailnets.main = {
          kind = "tailscale";
          suffix = "plain.ts.net";
          apiKeyRef = "sops:plain/net#tailscale/api_key";
        };
      };
    };
}
