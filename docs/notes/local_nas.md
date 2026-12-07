# A local stand-in for the lab NAS

Some machines cannot reach the lab NAS: a home lab, a demo board, or a scope
off the institute network. They can still exercise trappyscopes' settings
sync (`config_server`) and data sync (`file_server`) against a **Samba server
on the machine itself**. It uses the same share names and protocol as the NAS,
so the same code paths run:

- `config_server`: `mount -t cifs`, then rsync;
- `file_server`: rclone's SMB backend.

First set up on `homelab` (Pi 4B, Raspberry Pi OS trixie), 2026-12-07.

**What differs from the real NAS:** the data stays on the machine's own disk, and
there is no second machine, so a "transfer" is local.

## 1. Install and create the shares

```bash
sudo apt-get install -y samba cifs-utils        # cifs-utils: the config sync mounts with mount -t cifs
sudo useradd -M -s /usr/sbin/nologin trappy      # Samba-only user, no login
sudo mkdir -p /srv/trappynas/config_server /srv/trappynas/file_server
sudo chown -R "$USER:$USER" /srv/trappynas
sudo cp -p /etc/samba/smb.conf /etc/samba/smb.conf.bak-trappynas
```

Then add the shares in `/etc/samba/trappynas.conf`. Replace `trappyscope` with
the machine's login user; files written through the shares belong to that user.

```ini
[config_server]
   path = /srv/trappynas/config_server
   valid users = trappy
   force user = trappyscope
   read only = no

[file_server]
   path = /srv/trappynas/file_server
   valid users = trappy
   force user = trappyscope
   read only = no
```

Include that file at the end of `/etc/samba/smb.conf`, and limit who may
connect in its `[global]` section:

```bash
echo "include = /etc/samba/trappynas.conf" | sudo tee -a /etc/samba/smb.conf
sudo sed -i '/^\[global\]/a \   hosts allow = 127.0.0.1 192.168.1.0/24\n   hosts deny = 0.0.0.0/0' /etc/samba/smb.conf
sudo systemctl restart smbd
```

`hosts allow` admits the machine itself and the home network. Change
`192.168.1.0/24` to your network. **For this machine only**, use instead:

```
interfaces = lo
bind interfaces only = yes
```

## 2. Set the Samba password

Type it yourself. It is used only for these shares, not for logging in.

```bash
sudo smbpasswd -a trappy
```

## 3. Point trappyscopes at it

In `~/trappyverse/trappyconfig.yaml`, keep the full template and change only
these values:

```yaml
config:
  config_server:
    active: true
    server: 127.0.0.1
    share: config_server
    destination: ""          # the scope's folder is config_server/<name>
    username: trappy
    password: <the Samba password>

Experiment:
  file_server:
    active: true
    server: 127.0.0.1
    share: file_server
    destination: "{date}"    # experiments land in file_server/<YYYY_MM_DD>/
    username: trappy
    password: <the Samba password>
    protocol: smb
```

The data sync needs **rclone 1.60 or newer**. Debian trixie and Raspberry Pi OS
Bookworm ship 1.60.1.

## 4. Check

- **Settings sync:** launcher → *Configuration → Sync configuration file*. The first
  time it asks to create `config_server/<name>/`; answer yes. Then
  `ls /srv/trappynas/config_server/<name>/` should show `trappyconfig.yaml`.
- **Data sync,** in the CLI:

  ```python
  exp = Experiment("local_nas_test")
  exp.sync_dir()
  exp.close()
  ```

  The experiment should appear under `/srv/trappynas/file_server/<date>/local_nas_test/`.
- **From another computer on the network:** in macOS Finder, *Go → Connect to
  Server* → `smb://<host>.local/file_server`, as user `trappy`.

## Notes

- `config_server` copies all of `~/trappyverse/`, including `logs/` (the install
  logs) and the generated `wallpaper.png`.
- To remove everything:

  ```bash
  sudo apt-get remove samba
  sudo smbpasswd -x trappy
  sudo userdel trappy
  ```

  Then restore `smb.conf.bak-trappynas`, and delete `/srv/trappynas` once its
  data is no longer needed.
