# The estate tests/lab_e2e.sh deploys onto a scratch Proxmox: one container and
# one VM. `lab` is what the script knows of the node. No name of a real estate belongs here.
{ lab }:
let
  guest = vmid: kind: address: disk: {
    inherit vmid kind;
    on = "lab/${lab.node}";
    nixos.module = ./guest.nix;
    networkInterfaces = [
      {
        network = "lan";
        inherit address;
      }
    ];
    disks = [
      (
        {
          role = "root";
          size = 8;
        }
        // disk
      )
    ];
  };
in
{
  fleet = {
    sites.lab = {
      region = "lab";
      networks.lan = {
        cidr = "${lab.net}.0/24";
        gateway = "lab/lan/node";
        routers.node = {
          address = "${lab.net}.1";
          provides = [ "gateway" ];
        };
      };
      networks.outside.cidr = "${lab.host}/32";
      bridges.${lab.bridge}.network = "lab/lan";
      nodes.${lab.node} = {
        osType = "debian-pve";
        address = lab.host;
      };
      storage = {
        local = {
          type = "dir";
          path = "/var/lib/vz";
          content = [
            "vztmpl"
            "import"
          ];
        };
        ${lab.datastore} = {
          type = "lvmthin";
          vgname = "pve"; # described only: a storage of the node is not created from here
          thinpool = "data";
          content = [
            "rootdir"
            "images"
          ];
        };
      };
      images = {
        ct = {
          datastore = "lab/local";
          contentType = "vztmpl";
          fileName = "fleetkit-lab.tar.xz";
          node = "lab/${lab.node}";
          source = lab.images.ct;
          build.method = "nix";
        };
        vm = {
          datastore = "lab/local";
          contentType = "import";
          fileName = "fleetkit-lab.qcow2";
          node = "lab/${lab.node}";
          source = lab.images.vm;
          build.method = "nix";
        };
      };
      providers.proxmox = {
        api = "https://${lab.host}:8006/";
        tokenRef = "sops:trial/tf#token";
        insecureTls = true;
        ssh = {
          agent = true;
          username = "root";
        };
        ids.vmid.scope = "cluster";
        defaults = {
          console = "console";
          nic = {
            name = "eth0";
            bridge = "lab/${lab.bridge}";
          };
          operatingSystem = {
            type = "nixos";
            templateFileId = "local:vztmpl/fleetkit-lab.tar.xz";
          };
          startOnBoot = false;
          started = true;
        };
      };
    };
    operators = {
      principals.tester = {
        kind = "person";
        keys.ssh.lab = lab.key;
      };
      roles.admin = {
        account = "admin";
        can = [
          "login"
          "sudo"
          "deploy"
        ];
      };
      grants.tester-admin = {
        principals = [ "tester" ];
        role = "admin";
      };
    };
    estates.trial = {
      owner = "Trial";
      secrets = {
        backend = "sops";
        files.tf = {
          path = "secrets/tf.json";
          keys = [ "token" ];
        };
      };
      guestDefaults.defaultDatastore = "lab/${lab.datastore}";
    };
    guests.trial = {
      box = guest 9101 "lxc" "${lab.net}.21" { } // {
        source.template = "lab/ct";
      };
      machine = guest 9102 "vm" "${lab.net}.22" { interface = "virtio0"; } // {
        source.image = "lab/vm";
      };
    };
  };
}
