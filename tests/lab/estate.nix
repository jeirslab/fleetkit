# The estate tests/lab_e2e.sh deploys onto a scratch Proxmox: one container and
# one VM. `lab` is what the script knows of the node. No name of a real estate belongs here.
{ lab }:
{ lib, ... }:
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
  site = {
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
  };
  proxmox = site: bridge: {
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
        bridge = "${site}/${bridge}";
      };
      operatingSystem = {
        type = "nixos";
        templateFileId = "local:vztmpl/fleetkit-lab.tar.xz";
      };
      startOnBoot = false;
      started = true;
    };
  };
  trial = site: {
    cidr = "${lab.stageNet}.0/24";
    gateway = "${site}/trial/node";
    routers.node.address = "${lab.stageNet}.1";
  };
in
{
  fleet = {
    # Staged guests: a network of their own, which must not reach the guests'.
    # `annex` is the same server under its other address, declared as a second
    # one: what a replica goes through is then two connections, not two machines.
    sites.annex = site // {
      region = "annex";
      networks.trial = trial "annex";
      networks.lan.cidr = "${lab.net}.0/24";
      bridges.${lab.stageBridge}.network = "annex/trial";
      nodes.${lab.node} = {
        osType = "debian-pve";
        address = "${lab.net}.1";
      };
      images.ct = {
        datastore = "annex/local";
        contentType = "vztmpl";
        fileName = "fleetkit-lab.tar.xz";
      };
      providers.proxmox = proxmox "annex" lab.stageBridge;
    };
    sites.lab = site // {
      region = "lab";
      networks = {
        lan = {
          cidr = "${lab.net}.0/24";
          gateway = "lab/lan/node";
          routers.node = {
            address = "${lab.net}.1";
            provides = [ "gateway" ];
          };
        };
        trial = trial "lab";
        outside.cidr = "${lab.host}/32";
      };
      bridges.${lab.bridge}.network = "lab/lan";
      bridges.${lab.stageBridge}.network = "lab/trial";
      nodes.${lab.node} = {
        osType = "debian-pve";
        address = lab.host;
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
      providers.proxmox = proxmox "lab" lab.bridge;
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
      promotion.guests.box = {
        holds = [ "data" ];
        mode = lab.promotion;
      };
      staging = {
        targets = lib.genAttrs [ "lab" "annex" ] (at: {
          on = "${at}/${lab.node}";
          network = "${at}/trial";
          bridge = "${at}/${lab.stageBridge}";
          datastore = "${at}/${lab.datastore}";
          memoryMiB = 512;
        });
        guests.box = {
          method = lab.staging;
          target = if lab.staging == "replica" then "annex" else "lab";
          vmid = lab.stageId;
          address = "${lab.stageNet}.${toString (lab.stageId - 9100)}";
          # The data of the running guest came along.
          prepare = lib.optionalString (lab.staging != "throwaway") "grep -q kept /var/lib/lab-data";
        };
      };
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
