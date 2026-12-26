/* The hub kit's look: day or night, and the app's palettes (a copy of the kit's own file,
   its header shortened; a change belongs in the kit). A classic script, no
   build step, loaded in the page's <head> before its stylesheets, so the first paint already has the right colours:

     <script src="/ui/look.js" data-look="focus"></script>          data-look: the id of the app's look (web/look.json)

   - The kit gives the names (ui/tokens.css) and this setting; the app writes its colours, web/look.css, one rule per
     palette ([data-palette="prune"]), and the list of its palettes, web/look.json (hubui.look/v1; data-list names
     another same-origin path). No colour is written in the list: a swatch wears data-palette and shows the CSS's own.
   - Two separate choices on <html>: data-theme (light, dark, or none: the machine's default, else the system's) and
     data-palette (none: the first palette).
   - Shared by a cookie, which a port does not divide as it does localStorage: hubkit.theme by every kit app this
     browser opens on the same host, hubkit.palette.<look id> by the apps of one look. They hold the choice, nothing
     else. Without cookies (an artifact, a file), the choice stays in this page's localStorage.
   - hubui.look.setTheme('light' | 'dark' | 'auto'), setPalette(id | 'auto'), theme(), palette(); the devkit's
     hubKit.setTheme and setPalette are the same. Each change is told on the document, hubkit:theme and hubkit:palette.
   - hubui.look.mount(el): the setting itself, a button per palette (when there are two or more) and day, night, auto.
   Every word is written with textContent. */
(function (root) {
  "use strict";
  var hubui = root.hubui || (root.hubui = {});
  var look = hubui.look || (hubui.look = {});
  var doc = root.document;
  var html = doc.documentElement;
  var me = doc.currentScript;
  var ID = /^[a-z0-9][a-z0-9-]{0,39}$/;
  var YEAR = 31536000;

  look.version = "1";
  look.id = me && ID.test(me.dataset.look || "") ? me.dataset.look : "";
  var listAttr = (me && me.dataset.list) || "/look.json";
  // The list is one of the app's own files: a same-origin path, never another host.
  var LIST = /^\/(?!\/)[A-Za-z0-9/_.-]*$/.test(listAttr) ? listAttr : null;
  look.text = Object.assign({
    palette: "Couleurs",
    theme: "Jour ou nuit",
    auto: "Auto",
    light: "Jour",
    dark: "Nuit"
  }, look.text || {});

  // ---- The choice kept: a cookie, else this browser's storage.
  function local(k, v) {
    try {
      if (v === undefined) return root.localStorage.getItem("hubkit:" + k);
      if (v === null) root.localStorage.removeItem("hubkit:" + k); else root.localStorage.setItem("hubkit:" + k, v);
    } catch (_) { /* no storage here */ }
    return null;
  }
  function cookie(name) {
    try {
      var all = doc.cookie.split(/;\s*/);
      for (var i = 0; i < all.length; i++) if (all[i].indexOf(name + "=") === 0) return all[i].slice(name.length + 1);
    } catch (_) { /* a sandboxed page refuses the read */ }
    return null;
  }
  function keep(name, value) {
    try { doc.cookie = name + "=" + value + "; Path=/; Max-Age=" + YEAR + "; SameSite=Lax"; } catch (_) { /* refused */ }
    return cookie(name) === value;
  }
  var paletteKey = function () { return "palette." + look.id; };
  /** What was chosen: 'light', 'dark', 'auto', or null when nobody chose yet. */
  function keptTheme() {
    var t = cookie("hubkit.theme") || local("theme");
    return t === "light" || t === "dark" || t === "auto" ? t : null;
  }
  function keptPalette() {
    if (!look.id) return null;
    var p = cookie("hubkit." + paletteKey()) || local(paletteKey());
    return p && p !== "auto" && ID.test(p) ? p : null;
  }
  function save(key, value) {
    if (keep("hubkit." + key, value)) local(key, null); else local(key, value === "auto" ? null : value);
  }

  // The hub passes the machine's ui.theme in the address; the devkit keeps it too, later in the page.
  var asked = /[?&]hubtheme=(light|dark|auto)(?:&|$)/.exec(root.location ? root.location.search : "");
  if (asked) local("theme-default", asked[1]);
  // A choice made in this app before the apps shared it becomes the choice for all, unless one was made since.
  var before = local("theme");
  if ((before === "light" || before === "dark") && !cookie("hubkit.theme")) save("theme", before);
  else if (before && cookie("hubkit.theme")) local("theme", null);

  // ---- What the page wears.
  var system = root.matchMedia ? root.matchMedia("(prefers-color-scheme: dark)") : null;
  var list = null, reading = null, shown = { theme: null, resolved: null, palette: null };

  look.theme = function () {
    var t = keptTheme();
    if (!t || t === "auto") t = local("theme-default");
    if (t !== "light" && t !== "dark") t = "auto";
    return { theme: t, resolved: t !== "auto" ? t : system && system.matches ? "dark" : "light" };
  };
  /** The palette's id; '' before the list is read when nothing was chosen (the first one). */
  look.palette = function () {
    var p = keptPalette();
    if (!list) return p || "";
    for (var i = 0; i < list.palettes.length; i++) if (list.palettes[i].id === p) return p;
    return list.palettes.length ? list.palettes[0].id : "";
  };
  function tell(type, detail) { doc.dispatchEvent(new root.CustomEvent(type, { detail: detail })); }
  function wear() {
    var t = look.theme(), p = look.palette();
    if (t.theme === "auto") { delete html.dataset.theme; html.style.colorScheme = ""; }
    else { html.dataset.theme = t.theme; html.style.colorScheme = t.theme; }
    if (p) html.dataset.palette = p; else delete html.dataset.palette;
    var themeNew = t.theme !== shown.theme || t.resolved !== shown.resolved, paletteNew = p !== shown.palette;
    shown = { theme: t.theme, resolved: t.resolved, palette: p };
    if (themeNew) tell("hubkit:theme", t);
    if (paletteNew) tell("hubkit:palette", { look: look.id, palette: p });
    if (themeNew || paletteNew) dress();
  }
  /** The browser's own bar (a phone's top of screen) wears the top bar's colour, in an app that has a look. */
  function dress() {
    var meta = look.id && doc.body && doc.querySelector ? doc.querySelector('meta[name="theme-color"]') : null;
    if (!meta || !root.getComputedStyle) return;
    var probe = doc.createElement("i");
    probe.className = "ui-look-probe";
    doc.body.appendChild(probe);
    var c = root.getComputedStyle(probe).backgroundColor;
    doc.body.removeChild(probe);
    // Before the stylesheets are there the probe has no colour: the page's own value stays.
    var none = !c || c === "transparent" || (c.split(",").length === 4 && /,\s*0\)$/.test(c));
    if (!none) meta.setAttribute("content", c);
  }

  look.setTheme = function (t) { save("theme", t === "light" || t === "dark" ? t : "auto"); wear(); };
  look.setPalette = function (id) {
    if (!look.id) return false;
    if (id !== "auto" && !ID.test(String(id))) return false;
    if (id !== "auto" && list && !list.palettes.some(function (p) { return p.id === id; })) return false;
    save(paletteKey(), id);
    wear();
    return true;
  };

  /**
   * A look.json as this kit reads it: { id, name, palettes: [{ id, name }] }, or null when it is not one. A key it does
   * not know is ignored (extends and look are kept for looks within a look); so is a palette without a valid id.
   */
  look.parse = function (json) {
    if (!json || json.kind !== "hubui.look/v1" || !ID.test(String(json.id)) || !Array.isArray(json.palettes)) return null;
    var seen = {};
    var palettes = json.palettes.filter(function (p) {
      var ok = p && typeof p.id === "string" && ID.test(p.id) && p.id !== "auto" && !seen[p.id];
      if (ok) seen[p.id] = true;
      return ok;
    }).map(function (p) { return { id: p.id, name: String(p.name || p.id) }; });
    return { id: json.id, name: String(json.name || json.id), palettes: palettes };
  };
  /** The app's list, read once; null when it has none, or one of another look. */
  look.list = function () {
    if (reading) return reading;
    if (!look.id || !LIST || !root.fetch) return Promise.resolve(null);
    reading = root.fetch(LIST).then(function (r) { return r.ok ? r.json() : null; }).then(function (json) {
      var got = look.parse(json);
      if (!got || got.id !== look.id) return null;
      list = got;
      wear();
      return got;
    }).catch(function () { reading = null; return null; });
    return reading;
  };

  // ---- The setting.
  function make(tag, cls, text) {
    var e = doc.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function choices(label, items, pick) {
    var box = make("div", "ui-look-row");
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", label);
    var buttons = items.map(function (it) {
      var b = make("button", "ui-look-choice");
      b.type = "button";
      // The change is on the page at once: no wait to show.
      b.setAttribute("data-ui-instant", "");
      if (it.swatch) {
        var s = make("span", "ui-swatch");
        s.setAttribute("data-palette", it.id);
        s.setAttribute("aria-hidden", "true");
        b.appendChild(s);
      }
      b.appendChild(make("span", "", it.name));
      b.addEventListener("click", function () { pick(it.id); });
      box.appendChild(b);
      return { id: it.id, el: b };
    });
    return { box: box, show: function (id) { buttons.forEach(function (b) { b.el.setAttribute("aria-pressed", String(b.id === id)); }); } };
  }
  /**
   * The setting in el (an element or a selector): the palettes, when the app has two or more, and day, night, auto. It
   * follows a choice made elsewhere (another app, the devkit's button). Resolves to { el, destroy() }.
   */
  look.mount = function (el) {
    var host = typeof el === "string" ? doc.querySelector(el) : el;
    if (!host) return Promise.reject(new Error("hubui.look.mount: no element"));
    return look.list().then(function (got) {
      var box = make("div", "ui-look"), rows = [];
      if (got && got.palettes.length > 1) {
        var pal = choices(look.text.palette, got.palettes.map(function (p) { return { id: p.id, name: p.name, swatch: true }; }), look.setPalette);
        box.appendChild(make("p", "ui-look-label", look.text.palette));
        box.appendChild(pal.box);
        rows.push(function () { pal.show(look.palette()); });
      }
      var day = choices(look.text.theme, ["auto", "light", "dark"].map(function (t) { return { id: t, name: look.text[t] }; }), look.setTheme);
      box.appendChild(make("p", "ui-look-label", look.text.theme));
      box.appendChild(day.box);
      rows.push(function () { day.show(keptTheme() || "auto"); });
      var show = function () { rows.forEach(function (f) { f(); }); };
      show();
      host.appendChild(box);
      doc.addEventListener("hubkit:theme", show);
      doc.addEventListener("hubkit:palette", show);
      return {
        el: box,
        destroy: function () {
          doc.removeEventListener("hubkit:theme", show);
          doc.removeEventListener("hubkit:palette", show);
          if (box.parentNode) box.parentNode.removeChild(box);
        }
      };
    });
  };

  wear();
  if (system && system.addEventListener) system.addEventListener("change", wear);
  // A choice made in another app while this page was behind: read again when it comes back to the front.
  doc.addEventListener("visibilitychange", function () { if (doc.visibilityState === "visible") wear(); });
  if (root.addEventListener) {
    root.addEventListener("pageshow", wear);
    root.addEventListener("load", dress);
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
