# Run LitterWatch on Oracle Cloud's free tier

This puts LitterWatch on a small server that's always on, so it keeps fixing the robot when your Mac is off. You
check and control it from a web page on your iPhone or Mac. It takes about 30 minutes, most of it Oracle's sign-up.

Oracle's console changes its wording now and then; if a button isn't where this says, look for the nearest match.

## 1. Sign up (free)

1. Go to <https://www.oracle.com/cloud/free/> and click **Start for free**.
2. Choose a **home region** near you. You can't change it later.
3. Oracle asks for a card to check you're a real person. The free account can't be charged unless you upgrade it
   yourself, which you never need to do for this.
4. Wait for the email saying the account is ready (minutes, sometimes longer).

## 2. Create the server

1. Sign in at <https://cloud.oracle.com>. Open the menu (☰) → **Compute** → **Instances** → **Create instance**.
2. **Name:** `litterwatch`.
3. **Image and shape** → **Edit**:
   - **Change image** → **Canonical Ubuntu** → **24.04** (not 22.04). Select it.
   - **Change shape** → **Specialty and previous generation** → **VM.Standard.E2.1.Micro** (marked
     *Always Free-eligible*). If Oracle says it's out of capacity, use **Ampere** → **VM.Standard.A1.Flex** with
     1 OCPU and 6 GB instead; that's free too.
4. **Networking:** leave the defaults. Make sure **Assign a public IPv4 address** is on.
5. **Add SSH keys:** choose **Generate a key pair for me** and click **Save private key**. It downloads a file
   ending in `.key`. Keep it; it's how you get into the server.
6. Click **Create**. When the status says **Running**, copy the **Public IP address**.

## 3. Let web traffic in

Oracle blocks everything except SSH by default.

1. On the instance's page, open the **subnet** link (under *Primary VNIC* or the **Networking** tab).
2. Open **Security Lists** (or **Security**) → **Default Security List for …** → **Add Ingress Rules**.
3. Fill in: **Source CIDR** `0.0.0.0/0`, **IP Protocol** `TCP`, **Destination Port Range** `80,443`.
   Click **Add Ingress Rules**.

## 4. Optional: get told if the server stops

Oracle can stop free servers that sit idle for a week, and LitterWatch uses very little. A free healthchecks.io
check emails you if the server goes quiet, so you can start it again.

1. Sign up at <https://healthchecks.io> (free) and add a check.
2. Set **Period** to 5 minutes and **Grace** to 15 minutes.
3. Copy its ping URL (`https://hc-ping.com/…`). You'll paste it in the next step.

## 5. Install LitterWatch

On your Mac, open Terminal and run these, using the name of the key file you downloaded and your server's IP:

```bash
chmod 600 ~/Downloads/ssh-key-*.key
ssh -i ~/Downloads/ssh-key-*.key ubuntu@YOUR.SERVER.IP
```

Type `yes` if it asks about the fingerprint. You're now on the server. Run:

```bash
curl -fsSL https://raw.githubusercontent.com/blakeneyc-a11y/Literrobot/main/server/install.sh | sudo bash
```

It takes a few minutes. Paste the healthchecks.io URL when asked, or press Return to skip. At the end it prints:

- **Your page**, like `https://132-145-10-20.sslip.io`
- **Page password**, like `k7mq-x2pd-…`. Save it now (for example in the iPhone Passwords app); it isn't shown again.

If it says the page doesn't answer from the internet, step 3 didn't take. Fix it and run `sudo litterwatch-update`.

Type `exit` to leave the server.

## 6. Set it up on your iPhone

1. Open your page in Safari and enter the page password.
2. Sign in with your Whisker account, as in the Mac app.
3. **Settings → Notifications → On your iPhone:** enter your ntfy topic (the same one as on the Mac, or click
   **New** and subscribe to it in the ntfy app). Click **Test**.
4. Share button → **Add to Home Screen**, so it opens like an app.

## 7. Stop the Mac fixing too

Only one LitterWatch should restart the robot. In the Mac app, turn off **Restart when it gets stuck** (Status
tab), or quit the Mac app. You can keep it running for the menu bar and the desktop widget.

## Afterwards

- **Updates:** the page checks once a day and shows an **Update** button (Settings → Updates). Or, on the
  server: `sudo litterwatch-update`.
- **Change the page password:** on the server, `sudo litterwatch-password`. Every phone and browser has to sign
  in again.
- **If the page stops answering:** in the Oracle console, open the instance and click **Start** if it's stopped.
  LitterWatch starts by itself when the server does.
- **Add the healthchecks.io URL later:** on the server,
  `sudo sed -i 's|^HEALTHCHECK_URL=.*|HEALTHCHECK_URL=https://hc-ping.com/YOUR-ID|' /etc/litterwatch.env` then
  `sudo systemctl restart litterwatch`.
- **Logs:** Settings → Open log on the page, or `journalctl -u litterwatch -f` on the server.

## What's where

- The page is public on the internet but needs the page password. It's served over HTTPS (a free Let's Encrypt
  certificate, renewed automatically by Caddy). After 10 wrong passwords from one address, that address is locked
  out for 15 minutes.
- Your Whisker password is in `/var/lib/litterwatch/whisker.json`, readable only by the `litterwatch` user that
  runs the service, and is sent only to Whisker.
- Code: `/opt/litterwatch`. Settings and logs: `/var/lib/litterwatch`. Service: `litterwatch` (systemd).
