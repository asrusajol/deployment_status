/* Desktop popups and the beep, shared by the Request page (request_list.html) and the
   Support alerts every page of the deploy team carries (_support_alerts.html).

   Popups use the browser's own Notification API: they work while a tab is open somewhere,
   even minimized, but NOT after the browser is closed (that needs real Web Push: VAPID
   keys, a service worker, server-stored subscriptions). */
(function () {
  function beep() {
    try {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      var ctx = new Ctx();
      var oscillator = ctx.createOscillator();
      var gain = ctx.createGain();
      oscillator.type = "sine";
      oscillator.frequency.value = 880;
      gain.gain.setValueAtTime(0.2, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.5);
      oscillator.connect(gain);
      gain.connect(ctx.destination);
      oscillator.start();
      oscillator.stop(ctx.currentTime + 0.5);
    } catch (e) {
      // Browsers that block audio before any user interaction on the page, or lack
      // Web Audio support entirely: the refreshed page is still there.
    }
  }

  function popup(event) {
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    try {
      var notification = new Notification(event.title, {
        body: event.body,
        tag: event.title + event.body, // de-dupes identical popups across rapid reloads
      });
      notification.onclick = function () {
        window.focus();
        notification.close();
        // Not from under an open pop-up: someone may be filling it in.
        if (event.url && !document.querySelector("dialog[open]")) window.location.href = event.url;
      };
    } catch (e) {
      // Some browsers throw if notifications are disabled at the OS level even
      // though `Notification.permission` reads "granted" — the beep still fired.
    }
  }

  // events: [{ title, body, url (optional: opened on click) }]
  window.dtAlert = function (events) {
    if (!events.length) return;
    beep();
    events.forEach(popup);
  };

  // The toolbar's "Enable Desktop Notifications" (_enable_alerts.html).
  document.addEventListener("DOMContentLoaded", function () {
    var enableButton = document.getElementById("enable-notifications-button");
    var enabledNotice = document.getElementById("notifications-enabled-notice");
    if (!enableButton || !("Notification" in window)) return;
    if (Notification.permission === "granted") {
      enabledNotice.hidden = false;
    } else if (Notification.permission === "default") {
      // Must be requested from a user gesture (this click), not on page load, or
      // most browsers silently ignore the request instead of showing the prompt.
      enableButton.hidden = false;
      enableButton.addEventListener("click", function () {
        Notification.requestPermission().then(function (permission) {
          enableButton.hidden = true;
          if (permission === "granted") enabledNotice.hidden = false;
        });
      });
    }
    // permission === "denied": the browser blocks it, so only the beep is left.
  });
})();
