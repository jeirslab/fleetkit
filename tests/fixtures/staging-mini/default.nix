# staging-mini: an estate of made-up names on two sites that stages its guests
# with every method (tests/staging.sh). Example names and addresses only.
_:
let
  site = region: net: node: {
    inherit region;
    networks = {
      shop = {
        cidr = "${net}.0.0/24";
        gateway = "${region}/shop/edge";
        routers.edge.address = "${net}.0.1";
      };
      trial = {
        cidr = "${net}.9.0/24";
        gateway = "${region}/trial/edge";
        routers.edge.address = "${net}.9.1";
      };
    };
    bridges = {
      br0 = {
        network = "${region}/shop";
        vlans.trial = 9;
      };
      br9.network = "${region}/trial";
    };
    nodes.${node} = {
      osType = "debian-pve";
      address = "${net}.0.10";
    };
    storage = {
      fast = {
        type = "lvmthin";
        vgname = "vg";
        thinpool = "fast";
        content = [ "rootdir" ];
      };
      tank = {
        type = "zfspool";
        pool = "tank";
        content = [ "rootdir" ];
      };
      plain = {
        type = "dir";
        path = "/srv";
        content = [
          "vztmpl"
          "rootdir"
        ];
      };
    };
    images.base = {
      datastore = "${region}/plain";
      contentType = "vztmpl";
      fileName = "base.tar.zst";
    };
    providers.proxmox = {
      api = "https://${net}.0.10:8006/";
      tokenRef = "sops:bakery/main#token";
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
          bridge = "${region}/br0";
        };
        operatingSystem = {
          type = "nixos";
          templateFileId = "plain:vztmpl/base.tar.zst";
        };
        startOnBoot = true;
        started = true;
      };
    };
  };
  guest = vmid: disks: {
    inherit vmid;
    kind = "lxc";
    on = "north/anvil";
    nixos.module = ../hive-mini/guest.nix;
    networkInterfaces = [
      {
        network = "shop";
        address = "10.3.0.${toString (vmid - 100)}";
      }
    ];
    disks = [
      {
        role = "root";
        size = 8;
        datastore = "north/fast";
      }
    ]
    ++ disks;
  };
  data = datastore: more: {
    role = "mount";
    path = "/data";
    size = "20G";
    datastore = "north/${datastore}";
  } // more;
  staged = method: vmid: {
    inherit method vmid;
    target = "bench";
    address = "10.3.9.${toString (vmid - 900)}";
  };
in
{
  fleetkit.keys = {
    ageDir = "keys/age";
    sshDir = "keys/ssh";
  };
  fleet = {
    sites.north = site "north" "10.3" "anvil";
    sites.south = site "south" "10.4" "hammer";
    guests.bakery = {
      menu = guest 111 [ ];
      till = guest 112 [ (data "tank" { backup = true; }) ];
      ledger = guest 113 [ (data "fast" { }) ];
      oven = guest 114 [ ];
      stock = guest 115 [ (data "fast" { backup = true; }) ];
      sign = guest 116 [ ];
    };
    estates.bakery = {
      owner = "Bakery";
      secrets = {
        backend = "sops";
        files.main = {
          path = "secrets/main.yaml";
          keys = [ "token" ];
        };
      };
      # Who decides: the guest over its classes over the estate over fleetkit's own default.
      promotion = {
        classes.kiosk = "approval";
        guests = {
          menu.holds = [ ];
          till.holds = [ "data" ];
          ledger = {
            holds = [ "data" ];
            mode = "automatic";
          };
          oven.holds = [ "kiosk" ];
          stock.holds = [ "network" ];
        };
      };
      staging = {
        targets = {
          bench = {
            on = "north/anvil";
            network = "north/trial";
            bridge = "north/br0";
            datastore = "north/fast";
            cores = 2;
            memoryMiB = 1024;
          };
          away = {
            on = "south/hammer";
            network = "south/trial";
            bridge = "south/br9";
            datastore = "south/plain";
          };
        };
        guests = {
          menu = staged "throwaway" 911;
          till = staged "copy" 912;
          ledger = staged "clone" 913 // {
            soak = 60;
          };
          oven = staged "standing" 914;
          stock = staged "replica" 915 // {
            target = "away";
            address = "10.4.9.15";
          };
          sign.method = "none";
        };
      };
    };
  };
}
