# Reelhouse Remote for Fire TV for Home Assistant

A remote for Fire TV sticks in Home Assistant, on **Fire OS** and on the newer **Vega OS**, without ADB. If you use
[Reelhouse](https://reelhouseapp.com), a self-hosted media server, it also shows what's playing on the stick.

Home Assistant's own way to a Fire TV is ADB, Android's debugging connection. Vega OS isn't Android, so that can't
work there. This integration speaks to the stick the way Amazon's Fire TV phone app does. Both systems have that
service, it needs no developer options, and it's paired once with a PIN shown on the TV.

## What it does

- **Every button**: arrows, select, back, home, menu, TV guide, play/pause, forward, rewind. Pressed once,
  several times, in a sequence, or held down to scroll. Volume and mute only work with some models and TVs.
- **On and off**: wakes the stick and puts it to sleep.
- **Apps**: the stick's own app list with its pictures. Opening an app wakes the stick first.
- **Reelhouse** is in the list too, though the stick leaves it out of its own. Other missing apps can be added.
- **What Reelhouse plays**: title, poster, how far in it is, playing or paused; for live TV the channel and the
  programme. With a bar to skip along, and a play and a pause of their own. This part is optional.
- **Typing** into a search box that's open on the TV.
- Each stick is a `remote` and a `media_player`, for dashboards and automations.
- If the router gives a stick another address, the integration finds it again, also when two sticks swap theirs.

You don't need Reelhouse for anything but showing what it plays.

## Installing

It needs Home Assistant 2026.12 or newer.

**From the Marketplace**

1. Open the **Marketplace** in Home Assistant and pick **Add from link**.
2. Paste this link, choose **Integration** as the type, and add it. Home Assistant asks you to connect a GitHub
   account first, if you haven't.

   ```
   https://github.com/grimreaper-byte/reelhouse-home-assistant
   ```
3. Install **Reelhouse Remote for Fire TV** and restart Home Assistant.

**By hand**

1. Copy the folder `custom_components/reelhouse_firetv` into the `custom_components` folder beside Home Assistant's
   `configuration.yaml`. Make that folder if it isn't there.
2. Restart Home Assistant.

## Adding a stick

1. Turn the TV on. Go to **Settings → Devices & services → Add integration** and look for **Reelhouse Remote
   for Fire TV**.
2. Pick the stick, or type its IP address, then type the PIN that the TV shows.

Do this for every stick. If Home Assistant runs in Docker without the host's network, it can't search for sticks: type
the address, and give the stick a fixed one in the router.

## Using it

A finished remote for a dashboard is in [dashboard-remote.yaml](dashboard-remote.yaml): **Add card → Manual**, paste
it in, and replace `fire_tv` with your stick's name.

In automations and scripts:

```yaml
# Wake the stick and open an app
- action: remote.turn_on
  target:
    entity_id: remote.fire_tv
  data:
    activity: Reelhouse

# Press buttons, one after the other
- action: remote.send_command
  target:
    entity_id: remote.fire_tv
  data:
    command: [down, down, select]
    delay_secs: 0.5

# Hold a button
- action: remote.send_command
  target:
    entity_id: remote.fire_tv
  data:
    command: down
    hold_secs: 1.5

# Type into the box that's open on the TV
- action: reelhouse_firetv.send_text
  target:
    entity_id: remote.fire_tv
  data:
    text: the cat in the hat
```

The buttons are `up`, `down`, `left`, `right`, `select`, `back`, `home`, `menu`, `guide`, `play_pause`, `forward`,
`rewind`, `volume_up`, `volume_down`, `mute`, `sleep`, `wakeup` and `power`. Names such as `DPAD_UP` and
`KEYCODE_HOME` work too.

**More apps:** Settings → Devices & services → Reelhouse Remote for Fire TV → the stick's cogwheel → More apps. One
app on each line, as `Name = app.id`.

## Showing what Reelhouse plays

A stick doesn't tell what's on it, but a [Reelhouse](https://reelhouseapp.com) server knows what its own apps play.
This needs an up-to-date Reelhouse server. For each stick:

1. Open Reelhouse on the TV.
2. In Home Assistant, go to **Settings → Devices & services → Reelhouse Remote for Fire TV**, open the stick's
   cogwheel, and pick **Show what Reelhouse plays**.
3. Pick the Reelhouse server, or type its address at home and pick **Add custom item**. A server in Docker often isn't
   found by itself.
4. Home Assistant shows a code. Approve it in Reelhouse: **Settings → Sign in a TV** in the app on a phone, or
   **Settings → Your account → Sign in a TV** in a browser. No password goes into Home Assistant.
5. Pick which of the TVs is this stick.

Approve the code as the person who is signed in to Reelhouse on that TV. To use another account, switch on **Let
others at home use it** in Reelhouse's settings on the TV; Home Assistant then shows only what that account may watch.

The media player then says `playing` and `paused`, which automations can use:

```yaml
# Dim the lights when a film starts, and bring them back when it's paused or over
- triggers:
    - trigger: state
      entity_id: media_player.fire_tv
      to: playing
      id: starts
    - trigger: state
      entity_id: media_player.fire_tv
      from: playing
      id: stops
  actions:
    - action: light.turn_on
      target:
        entity_id: light.living_room
      data:
        brightness_pct: "{{ 10 if trigger.id == 'starts' else 80 }}"
```

Going from one episode to the next doesn't count as stopping. To stop showing it, pick **Stop showing what Reelhouse
plays** under the same cogwheel, which also signs Home Assistant out of Reelhouse.

## Good to know

- **On and off are assumed.** A stick answers the same awake and asleep, so Home Assistant shows what was last asked
  for here. It can't see the real remote being used. Only Reelhouse, when that's set up, shows that a stick is awake.
- **What other apps play isn't shown**, such as YouTube or Netflix: neither the stick nor anything else tells.
- **Turning on leaves a stick that's awake where it is.** A sleeping Fire OS stick comes back where it was; the Vega
  OS one wakes to its own home screen.
- **Play and pause are one button** on the stick: pausing something that's already paused starts it again. Reelhouse
  has both, so there it doesn't.
- **Previous and next** on the media player are the stick's rewind and fast forward.
- **`power` is meant for the TV.** The Vega OS stick takes it and stays on itself; the older Fire OS one doesn't know
  it, and Home Assistant says so. Use `sleep` or *turn off* for the stick.
- **Volume and mute often do nothing**, though the stick answers OK. Fire TV remotes usually send them straight to
  the TV or soundbar by infrared, which a stick can't do, and Amazon's service on Fire OS allows them only on a few
  models. A soundbar on an optical cable can't be reached through the TV either, as that cable only carries sound. If
  the TV or soundbar is in Home Assistant too, let the volume buttons use that one, as shown below.
- **A sleeping stick says OK to every button** but only acts on `wakeup` and Home.
- The stick has to have power: one that's fed by the TV's USB port is gone when the TV is off.
- **Amazon doesn't document this service**, and made it for its own app. An update of the stick could change it or
  close it to others.
- **A pairing is as good as the remote in your hand**, and the sign-in at Reelhouse can do whatever that account can.
  Home Assistant keeps both in its own storage, like its other sign-ins, so they're in its backups too. The one at
  Reelhouse is listed there under **Your account → Apps and devices** as `Home Assistant (the stick's name)`, and can
  be removed.
- **A stick proves nothing about itself**: its certificate is its own, so Home Assistant can't check it. That's fine
  on a home network, but don't use this over one you share with strangers.
- The pictures in the list of apps come from Amazon's servers.

**Volume buttons for a TV or soundbar.** In the dashboard remote, change the actions of the two volume buttons
to this, with `volume_down` for the other one:

```yaml
tap_action:
  action: perform-action
  perform_action: media_player.volume_up
  target:
    entity_id: media_player.soundbar
```

## When something doesn't work

- **A stick stops answering** while it's plugged in: restart it. An older stick's service can jam when several
  programs talk to it at once; this integration only ever sends one thing at a time.
- **Home Assistant asks to pair again:** the stick has forgotten the pairing, after a reset for example. Turn the TV
  on and follow the page.
- **No TV is listed** when you set up Reelhouse: open Reelhouse on the TV, signed in as the person who approved the
  code.
- **Anything else:** open an issue on GitHub with the stick's model, and what Home Assistant's log says about
  `reelhouse_firetv`. Leave out PINs and passwords.

## Tried with

| | Fire TV Stick 4K Select (Vega OS) | Fire TV Stick 4K, 3rd gen, 2026 (Vega OS) | Fire TV 3rd gen, the pendant (Fire OS) |
|---|---|---|---|
| Buttons, apps, waking and sleeping | yes | yes | yes |
| What Reelhouse plays | yes | yes | yes |
| Typing into a search box | yes | not checked | yes |
| Volume and mute | the stick takes them; not yet seen on a TV | volume did nothing, with a soundbar on an optical cable | not supported by this model |
| `power`, for the TV | the stick takes it; not yet seen on a TV | not checked | not supported by this model |

Older sticks called Fire TV Stick 4K run Fire OS. Other models should work too. If you try one, an issue saying how it
went is welcome.

## Licence

[MIT](LICENSE).

Fire TV, Fire OS and Vega OS are Amazon's names. This project isn't made, endorsed or supported by Amazon or by the
Home Assistant project.
