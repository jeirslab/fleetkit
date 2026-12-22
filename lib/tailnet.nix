# mkTailnetTerraform: render one estate's managed Tailscale tailnet as a
# main.tf.json attrset (builtins.toJSON it). Evaluation only; nothing here runs
# tofu. The tailnet is the one of fleet.estates.<estate>.tailnets that sets
# oauthClient (modules/estates.nix; docs/tailnet.md):
#
#   mkTailnetTerraform { fleet; estate; } -> { terraform; provider; data; resource; locals; }
#
#   policy                 tailscale_acl.policy, the whole policy file. Empty
#                          sections are left out. Never overwrite_existing_content
#                          nor reset_acl_on_destroy: the provider then refuses to
#                          replace a policy that was not adopted, and dropping
#                          the policy from the model leaves it in the tailnet.
#   machineTags.<m>        tailscale_device_tags.tags-<m>: all of the machine's
#                          tags. The device id is read at deploy by the machine's
#                          full name, so one that registered again is found.
#   dns.splitNameservers   tailscale_dns_split_nameservers.split-<domain, "." as "-">
#
# The credentials are read through data.sops_file, never a literal.
{
  lib,
  fleet,
  estate,
}:
let
  where = "mkTailnetTerraform: fleet.estates.${estate}.tailnets";
  managed = lib.filterAttrs (_: t: t.oauthClient or null != null) (fleet.estates.${estate}.tailnets or { });
  t = lib.head (lib.attrValues managed);
  sopsRef = import ./secrets/sops-ref.nix { inherit fleet estate where; };
  id = sopsRef t.oauthClient.idRef;
  secret = sopsRef t.oauthClient.secretRef;

  # Text of the estate, not a Terraform expression.
  tfText = lib.replaceStrings [ "\${" "%{" ] [ "$\${" "%%{" ];
  policy = lib.filterAttrs (_: v: v != { } && v != [ ]) (removeAttrs t.policy [ "extra" ]) // t.policy.extra;

  resource = lib.filterAttrs (_: v: v != { }) {
    tailscale_acl = lib.optionalAttrs (t.policy != null) { policy.acl = tfText (builtins.toJSON policy); };
    tailscale_device_tags = lib.mapAttrs' (
      m: tags:
      lib.nameValuePair "tags-${m}" (
        {
          device_id = "\${data.tailscale_device.${m}.node_id}";
          inherit tags;
        }
        # A tag must be in the policy before a machine can have it.
        // lib.optionalAttrs (t.policy != null) { depends_on = [ "tailscale_acl.policy" ]; }
      )
    ) t.machineTags;
    tailscale_dns_split_nameservers = lib.mapAttrs' (
      domain: nameservers:
      lib.nameValuePair "split-${lib.replaceStrings [ "." ] [ "-" ] domain}" { inherit domain nameservers; }
    ) t.dns.splitNameservers;
  };
in
if managed == { } then
  throw "${where}: none sets oauthClient: the estate has no managed tailnet"
else
  {
    terraform.required_providers = {
      tailscale = {
        source = "tailscale/tailscale";
        version = "0.30.0";
      };
      sops = {
        source = "carlpett/sops";
        version = "1.4.1";
      };
    };
    provider.tailscale = {
      oauth_client_id = id.expr;
      oauth_client_secret = secret.expr;
    };
    data = {
      sops_file = {
        ${id.name}.source_file = id.path;
      }
      // {
        ${secret.name}.source_file = secret.path;
      };
    }
    // lib.optionalAttrs (t.machineTags != { }) {
      tailscale_device = lib.mapAttrs (m: _: { name = "${m}.${t.suffix}"; }) t.machineTags;
    };
    inherit resource;
    locals = { };
  }
