// Wyze Agora ("lake") live-view card. Plays the browser-side Agora RTC stream
// for Wyze cameras that stream via Agora (Cam Pan v4, Solar Cam Pan). Fresh
// credentials come from the wyzeapi/agora_stream_info websocket command.
// Adapted from SecKatie/ha-wyzeapi#917.

const ENCRYPTION_MODES = {
  1: "aes-128-xts",
  2: "aes-128-ecb",
  3: "aes-256-xts",
  4: "sm4-128-ecb",
  5: "aes-128-gcm",
  6: "aes-256-gcm",
  7: "aes-128-gcm2",
  8: "aes-256-gcm2",
};

// Shared by the card and the enlarged view, which lives outside the card's
// shadow root (so dashboard layout cannot clip it) and needs its own copy.
const PLAYER_CSS = `
  .wrap { position: relative; width: 100%; background: #000; border-radius: var(--ha-card-border-radius, 12px); overflow: hidden; cursor: pointer; }
  .player { width: 100%; aspect-ratio: 16 / 9; }
  /* Status text overlays the video, so it takes no room when empty. */
  .msg { position: absolute; left: 0; right: 0; bottom: 0; color: #ddd; font: 14px system-ui, sans-serif; padding: 12px; }
  .msg:empty { display: none; }
`;

const OVERLAY_CSS = `
  .backdrop { position: fixed; inset: 0; z-index: 9999; display: flex; align-items: center; justify-content: center; background: rgba(0, 0, 0, 0.8); }
  .backdrop .wrap { cursor: default; }
  .pad { position: fixed; right: 24px; bottom: 24px; display: grid; grid-template: repeat(3, 52px) / repeat(3, 52px); gap: 4px; touch-action: none; user-select: none; -webkit-user-select: none; }
  .pad button { border: 0; border-radius: 50%; background: rgba(255, 255, 255, 0.18); color: #fff; font: 22px system-ui, sans-serif; cursor: pointer; touch-action: none; }
  .pad button:hover { background: rgba(255, 255, 255, 0.3); }
  .pad button.active { background: rgba(255, 255, 255, 0.55); }
  .pad .up { grid-area: 1 / 2; } .pad .left { grid-area: 2 / 1; } .pad .right { grid-area: 2 / 3; } .pad .down { grid-area: 3 / 2; }
  .pad .waypoint { grid-area: 2 / 2; font-size: 15px; font-weight: 600; }
  .pad .waypoint[hidden] { display: none; }
  .caption { position: fixed; right: 24px; bottom: 196px; width: 164px; text-align: center; color: #fff; font: 13px system-ui, sans-serif; text-shadow: 0 1px 2px #000; }
  .caption:empty { display: none; }
  .sound { position: fixed; top: 16px; right: 72px; width: 44px; height: 44px; border: 0; border-radius: 50%; background: rgba(255, 255, 255, 0.15); color: #fff; font: 20px system-ui, sans-serif; cursor: pointer; }
  .sound.on { background: rgba(255, 255, 255, 0.4); }
  .close { position: fixed; top: 16px; right: 16px; width: 44px; height: 44px; border: 0; border-radius: 50%; background: rgba(255, 255, 255, 0.15); color: #fff; font: 24px system-ui, sans-serif; cursor: pointer; }
`;

const PAD_LABELS = { up: "▲", left: "◀", right: "▶", down: "▼" };
const ARROW_KEYS = {
  ArrowUp: "up",
  ArrowDown: "down",
  ArrowLeft: "left",
  ArrowRight: "right",
};

// Models that stream via Agora; matches LAKE_API_MODELS in lake.py.
const AGORA_MODELS = ["HL_PAN4", "ME_WCO3"];

function b64ToBytes(b64) {
  return Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
}

class WyzeAgoraCard extends HTMLElement {
  setConfig(config) {
    if (!config || !config.entity) {
      throw new Error("wyze-agora-card: 'entity' is required");
    }
    const previous = this._config;
    this._config = config;
    if (!this._built) {
      this._build();
    }
    // The editor's preview reuses the card: reconnect when the camera or
    // the requested resolution changes.
    if (
      previous &&
      this._started &&
      (previous.entity !== config.entity || previous.resolution !== config.resolution)
    ) {
      this._collapse();
      this._cloudWaypoints = null;
      this._cloudWaypointsLoaded = false;
      this._stop().then(() => {
        this._started = false;
        if (this._hass && this.isConnected) this._start();
      });
    }
  }

  static getConfigElement() {
    return document.createElement("wyze-agora-card-editor");
  }

  // A new card starts on the first camera that streams via Agora.
  static getStubConfig(hass) {
    const states = (hass && hass.states) || {};
    const entity =
      Object.keys(states).find(
        (id) =>
          id.startsWith("camera.") &&
          AGORA_MODELS.includes((states[id].attributes || {}).model_name),
      ) || "";
    return { entity };
  }

  set hass(hass) {
    this._hass = hass;
    if (this._config && !this._started) {
      this._start();
    }
  }

  getCardSize() {
    return 5;
  }

  _build() {
    this._built = true;
    this._audioTracks = new Map();
    this.attachShadow({ mode: "open" });
    const style = document.createElement("style");
    style.textContent = `:host { display: block; }${PLAYER_CSS}
      .placeholder { width: 100%; background: #000; border-radius: var(--ha-card-border-radius, 12px); }`;
    this._wrap = document.createElement("div");
    this._wrap.className = "wrap";
    this._player = document.createElement("div");
    this._player.className = "player";
    this._msg = document.createElement("div");
    this._msg.className = "msg";
    this._wrap.appendChild(this._player);
    this._wrap.appendChild(this._msg);
    this.shadowRoot.appendChild(style);
    this.shadowRoot.appendChild(this._wrap);
    // Like other camera cards, a click opens a larger view.
    this._wrap.addEventListener("click", () => {
      if (!this._overlay) this._expand();
    });
  }

  // Move the live video into a full-window view. Moving the element keeps
  // the same Agora stream playing, so there is no reconnect.
  _expand() {
    const ratio = this._ratio || 16 / 9;
    const placeholder = document.createElement("div");
    placeholder.className = "placeholder";
    placeholder.style.aspectRatio = String(ratio);
    this.shadowRoot.replaceChild(placeholder, this._wrap);
    this._placeholder = placeholder;

    const host = document.createElement("div");
    const root = host.attachShadow({ mode: "open" });
    const style = document.createElement("style");
    style.textContent = PLAYER_CSS + OVERLAY_CSS;
    const backdrop = document.createElement("div");
    backdrop.className = "backdrop";
    const close = document.createElement("button");
    close.className = "close";
    close.setAttribute("aria-label", "Close");
    close.textContent = "✕";
    this._wrap.style.width = `min(94vw, calc(90vh * ${ratio}))`;
    backdrop.appendChild(this._wrap);
    backdrop.appendChild(close);
    const sound = document.createElement("button");
    sound.className = "sound";
    sound.addEventListener("click", () => this._setSound(!this._soundOn));
    backdrop.appendChild(sound);
    this._soundButton = sound;
    if (this._config.controls !== false) {
      backdrop.appendChild(this._buildPad());
      this._caption = document.createElement("div");
      this._caption.className = "caption";
      backdrop.appendChild(this._caption);
    }
    root.appendChild(style);
    root.appendChild(backdrop);

    backdrop.addEventListener("click", (ev) => {
      if (ev.target === backdrop) this._collapse();
    });
    close.addEventListener("click", () => this._collapse());
    this._onKey = (ev) => {
      if (ev.key === "Escape") {
        this._collapse();
        return;
      }
      const direction = ARROW_KEYS[ev.key];
      if (!direction || this._config.controls === false) return;
      ev.preventDefault();
      if (!ev.repeat) this._startMove(direction);
    };
    this._onKeyUp = (ev) => {
      if (ARROW_KEYS[ev.key] === this._moving) this._stopMove();
    };
    document.addEventListener("keydown", this._onKey);
    document.addEventListener("keyup", this._onKeyUp);
    document.body.appendChild(host);
    this._overlay = host;
    this._resumeVideo();
    // Sound starts off each time; the speaker button turns it on.
    this._setSound(false);
  }

  _collapse() {
    if (!this._overlay) return;
    this._stopMove();
    document.removeEventListener("keydown", this._onKey);
    document.removeEventListener("keyup", this._onKeyUp);
    this._wrap.style.width = "";
    if (this._placeholder && this._placeholder.parentNode) {
      this.shadowRoot.replaceChild(this._wrap, this._placeholder);
    } else {
      this.shadowRoot.appendChild(this._wrap);
    }
    this._overlay.remove();
    this._overlay = null;
    this._caption = null;
    this._waypointButton = null;
    this._soundButton = null;
    clearTimeout(this._captionTimer);
    this._placeholder = null;
    this._resumeVideo();
    this._setSound(false);
  }

  // Arrow pad for the enlarged view. Hold a button to turn the camera and
  // let go to stop, as in the Wyze app.
  _buildPad() {
    const pad = document.createElement("div");
    pad.className = "pad";
    for (const [direction, label] of Object.entries(PAD_LABELS)) {
      const button = document.createElement("button");
      button.className = direction;
      button.textContent = label;
      button.setAttribute("aria-label", `Turn camera ${direction}`);
      button.addEventListener("pointerdown", (ev) => {
        ev.preventDefault();
        try {
          // Keep getting pointerup even if the finger slides off the button.
          button.setPointerCapture(ev.pointerId);
        } catch (e) {
          // Not every pointer can be captured; pointerup still stops it.
        }
        button.classList.add("active");
        this._startMove(direction);
      });
      const release = () => {
        button.classList.remove("active");
        if (this._moving === direction) this._stopMove();
      };
      button.addEventListener("pointerup", release);
      button.addEventListener("pointercancel", release);
      button.addEventListener("lostpointercapture", release);
      button.addEventListener("contextmenu", (ev) => ev.preventDefault());
      pad.appendChild(button);
    }
    // The middle button steps through the waypoints, one per press.
    const waypoint = document.createElement("button");
    waypoint.className = "waypoint";
    waypoint.textContent = "WP";
    waypoint.title = "Next waypoint";
    waypoint.setAttribute("aria-label", "Go to the next waypoint");
    waypoint.addEventListener("click", () => this._nextWaypoint());
    pad.appendChild(waypoint);
    this._waypointButton = waypoint;
    this._updateWaypointButton();
    return pad;
  }

  // Waypoints from the card's config win; otherwise use the ones saved in
  // the Wyze app. Each is { name, horizontal, vertical }.
  _waypoints() {
    const configured = this._config && this._config.waypoints;
    if (Array.isArray(configured) && configured.length) {
      return configured
        .map((wp, i) => ({
          name: wp.name || `Waypoint ${i + 1}`,
          horizontal: Number(wp.horizontal),
          vertical: Number(wp.vertical),
        }))
        .filter((wp) => Number.isFinite(wp.horizontal) && Number.isFinite(wp.vertical));
    }
    return this._cloudWaypoints || [];
  }

  // The waypoints saved in the Wyze app, which Home Assistant reads from
  // Wyze's cloud. Once per page load is enough.
  async _loadCloudWaypoints() {
    if (this._cloudWaypointsLoaded) return;
    this._cloudWaypointsLoaded = true;
    try {
      const result = await this._hass.connection.sendMessagePromise({
        type: "wyzeapi/agora_waypoints",
        entity_id: this._config.entity,
      });
      this._cloudWaypoints = (result && result.waypoints) || [];
      console.info("wyze-agora-card: Wyze has", this._cloudWaypoints.length, "waypoints");
      this._updateWaypointButton();
    } catch (e) {
      // Try again on the next connection.
      this._cloudWaypointsLoaded = false;
      console.warn("wyze-agora-card: could not read waypoints", e && e.message ? e.message : e);
    }
  }

  _updateWaypointButton() {
    if (this._waypointButton) {
      this._waypointButton.hidden = this._waypoints().length === 0;
    }
  }

  // Go where the Wyze app goes when a waypoint is tapped.
  _nextWaypoint() {
    const list = this._waypoints();
    if (!list.length) return;
    this._stopMove();
    this._waypointIndex = ((this._waypointIndex ?? -1) + 1) % list.length;
    const wp = list[this._waypointIndex];
    this._sendAction("camera-position::set-position", {
      horizontal: wp.horizontal,
      vertical: wp.vertical,
    });
    this._showCaption(`${wp.name} (${this._waypointIndex + 1} of ${list.length})`);
  }

  _showCaption(text) {
    if (!this._caption) return;
    this._caption.textContent = text;
    clearTimeout(this._captionTimer);
    this._captionTimer = setTimeout(() => {
      if (this._caption) this._caption.textContent = "";
    }, 3000);
  }


  // The same commands the Wyze app sends while an arrow is held.
  _startMove(direction) {
    if (this._moving === direction) return;
    this._moving = direction;
    this._sendAction("camera-position::move-position", { direction, step: 1000 });
  }

  _stopMove() {
    if (!this._moving) return;
    this._moving = null;
    this._sendAction("camera-position::stop-move-position", {});
  }

  _sendAction(action, params) {
    const client = this._client;
    if (!client) return;
    this._tid = ((this._tid || Math.floor(Math.random() * 50000)) % 65000) + 1;
    this._sendCommand(client, {
      cmd: "run_action",
      action,
      params,
      tid: this._tid,
      ts: Date.now(),
    });
  }

  // Sound plays only in the enlarged view, and only after the speaker
  // button turns it on. The camera can send more than one audio track.
  _setSound(on) {
    this._soundOn = Boolean(on && this._overlay);
    for (const track of this._audioTracks.values()) {
      this._playAudio(track, this._soundOn);
    }
    const button = this._soundButton;
    if (button) {
      button.textContent = this._soundOn ? "🔊" : "🔇";
      button.classList.toggle("on", this._soundOn);
      button.setAttribute("aria-pressed", String(this._soundOn));
      button.setAttribute("aria-label", this._soundOn ? "Turn sound off" : "Turn sound on");
    }
  }

  _playAudio(track, on) {
    try {
      if (on) {
        track.play();
      } else {
        track.stop();
      }
    } catch (e) {
      console.warn("wyze-agora-card: could not change sound", e);
    }
  }

  // A moved <video> can pause in some browsers; start it again.
  _resumeVideo() {
    const video = this._player.querySelector("video");
    if (video && video.paused) video.play().catch(() => {});
  }

  _log(text) {
    this._msg.textContent = text;
  }

  async _start() {
    if (this._started) return;
    this._started = true;
    if (!window.isSecureContext || !window.crypto || !window.crypto.subtle) {
      // The camera's stream is encrypted, and browsers only offer the Web
      // Crypto API that decrypts it on secure (https) pages.
      this._started = false;
      this._log(
        "This camera's video is encrypted, which browsers only allow on " +
          "secure pages. Open Home Assistant over https:// to watch it.",
      );
      return;
    }
    if (!window.AgoraRTC) {
      this._started = false;
      this._log("Agora SDK not loaded.");
      return;
    }
    try {
      const info = await this._hass.connection.sendMessagePromise({
        type: "wyzeapi/agora_stream_info",
        entity_id: this._config.entity,
      });
      if (info.provider !== "lake") {
        this._log("This camera uses the standard camera card, not this one.");
        return;
      }
      await this._join(info);
    } catch (e) {
      this._log("Failed to start stream: " + (e && e.message ? e.message : e));
    }
  }

  async _join(info) {
    const client = window.AgoraRTC.createClient({ mode: "rtc", codec: "h264" });
    this._client = client;

    if (info.encryption_key && info.encryption_salt) {
      const mode = ENCRYPTION_MODES[info.encryption_mode] || "aes-128-gcm2";
      client.setEncryptionConfig(
        mode,
        info.encryption_key,
        b64ToBytes(info.encryption_salt),
      );
    }

    client.on("user-published", async (user, mediaType) => {
      await client.subscribe(user, mediaType);
      if (mediaType === "video") {
        this._hasVideo = true;
        this._msg.textContent = "";
        this._rejoinAttempts = 0;
        user.videoTrack.play(this._player, { fit: "contain" });
        this._fitToVideo();
      } else if (mediaType === "audio") {
        // Keep every audio track silent unless sound is on.
        this._audioTracks.set(user.uid, user.audioTrack);
        this._playAudio(user.audioTrack, Boolean(this._soundOn));
      }
    });
    client.on("user-unpublished", (user, mediaType) => {
      if (mediaType === "audio") this._audioTracks.delete(user.uid);
    });
    client.on("user-left", (user) => {
      this._audioTracks.delete(user.uid);
    });
    client.on("user-joined", (user) => {
      console.info("wyze-agora-card: user joined the channel", user.uid);
      this._identify(client, info);
      if (!this._hasVideo) this._log("Camera connected, waiting for video…");
    });
    client.on("stream-message", (uid, data) => {
      // Messages from the camera and other viewers, such as the Wyze app.
      let text;
      try {
        text = new TextDecoder().decode(data);
      } catch (e) {
        text = String(data);
      }
      console.debug("wyze-agora-card: message from", uid, text);
    });
    client.on("exception", (evt) => {
      console.warn("wyze-agora-card: Agora exception", evt);
    });
    client.on("connection-state-change", (cur, prev, reason) => {
      console.info("wyze-agora-card: connection", prev, "->", cur, reason || "");
      if (cur === "DISCONNECTED" || cur === "FAILED") {
        this._rejoin();
      }
    });

    this._hasVideo = false;
    this._log("Connecting to Agora…");
    await client.join(info.app_id, info.channel, info.token, info.uid);
    console.info("wyze-agora-card: joined the camera's channel");
    if (this._config.resolution) {
      this._sendCommand(client, [
        { cmd: "set_property", props: { "camera::resolution": this._config.resolution } },
      ]);
    }
    this._identify(client, info);
    // Load the Wyze app's waypoints, unless the card lists its own.
    if (!(this._config.waypoints || []).length) {
      this._loadCloudWaypoints();
    }
    if (!this._hasVideo) this._log("Connected, waiting for the camera…");
    clearTimeout(this._waitTimer);
    this._waitTimer = setTimeout(() => {
      if (!this._hasVideo && this._client === client) {
        this._log(
          "The camera has not sent video after 30 seconds. Close other live " +
            "views of this camera (Wyze app, other browser tabs) and reload.",
        );
      }
    }, 30000);
  }

  // my.wyze.com tells the camera which account is watching right after it
  // joins; without this the camera withdraws its video stream.
  _identify(client, info) {
    if (!info.user_id) return;
    this._sendCommand(client, [
      {
        cmd: "run_action",
        action: "sight-safe::check-user",
        params: { userId: info.user_id },
      },
    ]);
  }

  async _sendCommand(client, commands) {
    if (this._client !== client) return;
    try {
      await client.sendStreamMessage(JSON.stringify(commands));
      const first = Array.isArray(commands) ? commands[0] : commands;
      console.info("wyze-agora-card: sent", first.cmd, first.action || "");
    } catch (e) {
      console.warn("wyze-agora-card: could not send camera command", e);
    }
  }

  // Match the frame to the camera's picture so no black band is left over.
  _fitToVideo(attempt = 0) {
    const video = this._player.querySelector("video");
    if (!video) {
      if (attempt < 20) setTimeout(() => this._fitToVideo(attempt + 1), 250);
      return;
    }
    const apply = () => {
      if (video.videoWidth && video.videoHeight) {
        this._ratio = video.videoWidth / video.videoHeight;
        this._player.style.aspectRatio = `${video.videoWidth} / ${video.videoHeight}`;
        if (this._overlay) {
          this._wrap.style.width = `min(94vw, calc(90vh * ${this._ratio}))`;
        }
        if (this._placeholder) {
          this._placeholder.style.aspectRatio = String(this._ratio);
        }
      }
    };
    video.addEventListener("loadedmetadata", apply);
    video.addEventListener("resize", apply);
    apply();
  }

  async _rejoin() {
    if (this._rejoining || !this.isConnected) return;
    if ((this._rejoinAttempts || 0) >= 5) {
      this._log("Stream disconnected. Reload to retry.");
      return;
    }
    this._rejoining = true;
    this._rejoinAttempts = (this._rejoinAttempts || 0) + 1;
    try {
      await this._stop();
      this._started = false;
      const delay = Math.min(2000 * this._rejoinAttempts, 15000);
      await new Promise((resolve) => setTimeout(resolve, delay));
      if (!this.isConnected) return;
      await this._start();
    } finally {
      this._rejoining = false;
    }
  }

  async _stop() {
    // Capture and clear first: a concurrent _start() may reassign this._client
    // while leave() is awaiting, and we must not null out the new client.
    const client = this._client;
    this._client = null;
    for (const track of this._audioTracks.values()) this._playAudio(track, false);
    this._audioTracks.clear();
    try {
      if (client) await client.leave();
    } catch (e) {
      // ignore leave errors
    }
  }

  disconnectedCallback() {
    this._collapse();
    this._stop();
    this._started = false;
  }
}

customElements.define("wyze-agora-card", WyzeAgoraCard);

const EDITOR_SCHEMA = [
  {
    name: "entity",
    required: true,
    selector: { entity: { filter: [{ domain: "camera", integration: "wyzeapi" }] } },
  },
  {
    name: "resolution",
    selector: {
      select: {
        mode: "dropdown",
        options: [
          { value: "360p", label: "360p" },
          { value: "SD", label: "SD" },
          { value: "HD", label: "HD" },
          { value: "2k", label: "2K" },
        ],
      },
    },
  },
  { name: "controls", selector: { boolean: {} } },
  { name: "waypoints", selector: { object: {} } },
];

const EDITOR_LABELS = {
  entity: "Camera",
  resolution: "Resolution",
  controls: "Pan controls in the enlarged view",
  waypoints: "Waypoints",
};

const EDITOR_HELPERS = {
  resolution: "Leave empty to let the camera choose.",
  waypoints:
    "Optional. Leave empty to use the waypoints saved in the Wyze app, or " +
    "list your own: - name: Door, horizontal: 1000, vertical: 600",
};

// Visual editor, built from Home Assistant's own form element.
class WyzeAgoraCardEditor extends HTMLElement {
  setConfig(config) {
    this._config = config;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  _render() {
    if (!this._hass || !this._config) return;
    if (!this._form) {
      this._form = document.createElement("ha-form");
      this._form.computeLabel = (field) => EDITOR_LABELS[field.name] || field.name;
      this._form.computeHelper = (field) => EDITOR_HELPERS[field.name] || "";
      this._form.addEventListener("value-changed", (ev) => {
        ev.stopPropagation();
        this._changed(ev.detail.value);
      });
      this.appendChild(this._form);
    }
    this._form.hass = this._hass;
    this._form.schema = EDITOR_SCHEMA;
    // Pan controls are on unless the config turns them off.
    this._form.data = { ...this._config, controls: this._config.controls !== false };
  }

  // Keep the YAML minimal: drop empty fields and defaults.
  _changed(value) {
    const config = { ...this._config, ...value };
    if (!config.resolution) delete config.resolution;
    if (config.controls !== false) delete config.controls;
    if (
      config.waypoints == null ||
      (Array.isArray(config.waypoints) && config.waypoints.length === 0) ||
      (typeof config.waypoints === "object" && Object.keys(config.waypoints).length === 0)
    ) {
      delete config.waypoints;
    }
    this._config = config;
    this.dispatchEvent(
      new CustomEvent("config-changed", { detail: { config }, bubbles: true, composed: true }),
    );
  }
}

customElements.define("wyze-agora-card-editor", WyzeAgoraCardEditor);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "wyze-agora-card",
  name: "Wyze Agora Camera",
  description: "Live view for Wyze cameras that stream via Agora (Cam Pan v4, Solar Cam Pan).",
  preview: false,
});
