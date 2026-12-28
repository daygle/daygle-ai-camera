# Demo server for app reviewers

Google Play reviewers must be able to sign in to the Android app from anywhere,
at any time. This folder runs a separate Daygle server for them, with sample
footage in place of real cameras.

- **Three pretend cameras** play short clips: Parking Lot, Visitor Parking and
  Hallway. Between them they give live view, events, recordings, snapshots, the
  timeline and phone alerts.
- **Two logins**, an administrator and a viewer, with passwords made for you.
- **It cannot reach anything of yours.** Reviewers get an administrator login,
  so the server is on a network with no way out to the internet, to the computer
  it runs on or to your home network. Its alerts go to ntfy.sh through a relay
  that can reach nothing else.
- **It repairs itself.** Every night it is wiped and set up again, and if someone
  changes a password it is reset within 15 minutes.

Face recognition, sound detection and the AI descriptions are not set up. The app
works without them.

## What you need

- A Linux computer that is always on, with 2 processor cores, 4 GB of memory and
  30 GB of free disk. A small rented server is the best choice: strangers will be
  using it, and it stays up when your own server is off.
- Docker 28 or newer with its
  [Compose plugin](https://docs.docker.com/compose/install/linux/), and Git.
- A domain name on Cloudflare (the free plan is enough).

## Set it up

1. **Get the files.**

   ```bash
   git clone https://github.com/daygle/daygle-ai-camera.git
   ```

   ```bash
   cd daygle-ai-camera/demo && ./demo.sh start
   ```

   The first run only makes a file called `.env`, with new passwords in it.

2. **Make a tunnel.** In the Cloudflare dashboard, create a new Cloudflare
   Tunnel just for the demo. Do not reuse the one for your own server. Give it a
   public hostname such as `demo.yourdomain.com`, with the service set to
   `http://daygle:8080`. Leave Cloudflare Access and any bot challenge **off**
   for this hostname, as the app cannot get past them.

3. **Fill in `.env`.** Put the tunnel's token after `CLOUDFLARE_TUNNEL_TOKEN=`
   and the full address, starting with `https://`, after `DEMO_URL=`.

4. **Start it.** The first start downloads several gigabytes and can take a
   while.

   ```bash
   ./demo.sh start
   ```

5. **Keep it healthy.** Run `crontab -e` and add these two lines, with the right
   folder:

   ```
   15 3 * * *     /home/you/daygle-ai-camera/demo/demo.sh reset >> /tmp/daygle-demo.log 2>&1
   */15 * * * *   /home/you/daygle-ai-camera/demo/demo.sh check >> /tmp/daygle-demo.log 2>&1
   ```

6. **Try it yourself.** Sign in with the Android app on mobile data, not your
   home Wi-Fi, using both logins. After a reset, the first events and recordings
   appear within a minute or two.

## What to enter in Play Console

Show the address and logins:

```bash
./demo.sh logins
```

In Play Console, open **App access**, choose **All or some functionality is
restricted** and add one set of instructions for each login. For example:

> This app is a companion for a Daygle AI Camera server that people run
> themselves. We run a demo server with sample footage for review.
>
> 1. Open the app and enter the server address: https://demo.yourdomain.com
> 2. Sign in with the username and password given here. No other code is needed.
> 3. Events, Recordings and Snapshots open on today. New ones appear every few
>    minutes.
> 4. To see alerts, turn on notifications in the app's Settings. One
>    arrives every 10 to 15 minutes, when a person walks through the Hallway.

Say which login is the administrator and which is the viewer.

Keep the demo running after the app is approved, as updates can be reviewed too.

## Look after it

| Command | What it does |
| --- | --- |
| `./demo.sh logins` | Shows the address and both logins |
| `./demo.sh check` | Resets the demo if a login has stopped working |
| `./demo.sh reset` | Wipes what visitors changed or recorded and starts again |
| `./demo.sh stop` | Stops the demo. Remove the two crontab lines first, or they start it again |

To update it, run `git pull` and then `./demo.sh start`.

The passwords stay the same through resets. To change them, edit `.env`, run
`./demo.sh reset` and update Play Console.

## Credits

The clips are from Intel's
[sample-videos](https://github.com/intel-iot-devkit/sample-videos), used under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). They are resized, and
each has a pause added at the end.
