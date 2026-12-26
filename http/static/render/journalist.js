// SPDX-License-Identifier: AGPL-3.0-only
import { DivView } from "./div.js";
import { MenuButton } from "./menu-button.js";
import { ansi_fragment } from "./ansi.js";
import { fixed_format } from "./format_number.js";
import { focus_path } from "../lib/key_gate.js";
import { offer_drags } from "../lib/drag_source.js";
import { accept_drops } from "../lib/drop_target.js";
import { corner, cut_units, remainder, time_parts } from "./time-split.js";

// The search as the browser can mark it, case-insensitive; null when the browser's
// regex engine cannot compile what Python's could (no marks then).
function search_pattern(text, regex) {
  if (!text) return null;
  const source = regex ? text : text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  try {
    return new RegExp(source, "gi");
  } catch {
    return null; // JS and Python regex syntax differ; the filter itself ran on the server
  }
}

// The message's colours, then <mark> around each match of the search.
function paint_message(span, text, pattern) {
  span.replaceChildren(ansi_fragment(text));
  if (!pattern) return;
  const walker = document.createTreeWalker(span, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const node of nodes) {
    const out = [];
    let last = 0;
    for (const m of node.data.matchAll(pattern)) {
      if (!m[0]) continue; // an empty match marks nothing
      const mark = document.createElement("mark");
      mark.textContent = m[0];
      out.push(node.data.slice(last, m.index), mark);
      last = m.index + m[0].length;
    }
    if (!out.length) continue;
    out.push(node.data.slice(last));
    node.replaceWith(...out);
  }
}

const _xml_attr = (v) => v.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

// JournalistRender — <Journalist>: turns a chip's bare user_click into
// <click>#id/path</click> (a path segment is a node's name=, else its index as [N]),
// and a row's row_menu into a menu whose choice goes out as
// <line_pick mode= field= value=>#id</line_pick>. On ninja_visible the time the ninja's
// area shares goes to the corner and each visible row keeps the rest (time-split.js).
// A view bubbling place_views from deeper than its own children (a <row>'s
// <detail>) is placed here as an overlay next to its row's pooled element, moved
// on every ninja_visible, hidden while the row is off screen, removed with the row.
// The address bar is the view: view= from the server, plus top= while pinned
// (app/journalist/view_url.py reads it back; a link's at=/cursor= gives way to it).
// HISTORY    entry= one up: view= is pushed, a new entry, else the shown one is rewritten.
//            Back / Forward: <page_address query=>, the server shows it. go_back= one up (Escape in
//            the log): history.back(), only from an entry pushed here, so never out of the page.
// SELECTION  the ninja's ninja_select (text selected on one line), or text selected in a
//            line's detail within one block (the message, the explanation, a field's
//            value) with no line break in it — a long message wrapped is one line: a
//            button over its end offers to search it, saying how (search_mode=: RAM and
//            its size, or scan); a click sends <search text= literal="1">, the text
//            searched as is. Gone with the selection, or once clicked.
export class JournalistRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    // the corner: this machine's name, then the date the lines share (time-split.js)
    this._corner = QC("div.time-corner");
    this._host = QC("span.corner-host");
    this._corner_time = QC("span.corner-time");
    this._corner.append(this._host, this._corner_time);
    this.dom.append(this._corner);
    // the bar and the search row keep the corner's place: --corner-width, its width on every layout
    new ResizeObserver(() => {
      this.dom.style.setProperty("--corner-width", `${this._corner.offsetWidth}px`);
    }).observe(this._corner);
    this._show_host(node.AT`host` ?? "");
    this._menu = QC("div.row-menu");
    this._menu.hidden = true;
    this.dom.append(this._menu);
    this._search_button = QC("div.select-search");
    this._search_button.hidden = true;
    this._search_button.addEventListener("mousedown", (ev) => ev.preventDefault()); // the selection stays
    this._search_button.addEventListener("click", (ev) => {
      ev.stopPropagation();
      this._search_button.hidden = true;
      this.node.QE("send_message", [`<search text="${_xml_attr(this._search_button.dataset.text)}" literal="1">#${this.node.AT`id`}</search>`]);
    });
    this.dom.append(this._search_button);
    // a selection in a detail: looked at on release, or on each change made by keys
    this._ninja_selection = null; // the ninja's last ninja_select
    this._pressed = false;
    this.dom.addEventListener("pointerdown", (ev) => { this._pressed = !this._search_button.contains(ev.target); });
    document.addEventListener("pointerup", () => {
      if (!this._pressed) return;
      this._pressed = false;
      this._refresh_search_button();
    });
    document.addEventListener("selectionchange", () => { if (!this._pressed) this._refresh_search_button(); });
    // capture: a press anywhere else closes it before any handler can stop the event, and
    // its click goes nowhere — the press only closed; a key or a wheel close it too —
    // scrolled lines leave it pointing at another row
    this._swallow = false; // the click of the press that closed the menu
    const close_menu = (ev) => {
      if (ev.type === "pointerdown") this._swallow = false;
      if (this._menu.hidden || this._menu.contains(ev.target)) return;
      this._menu.hidden = true;
      this._swallow = ev.type === "pointerdown";
      if (ev.key === "Escape") ev.preventDefault(); // this Escape closed the menu, no more
    };
    for (const type of ["pointerdown", "keydown", "wheel"]) document.addEventListener(type, close_menu, { capture: true, passive: type !== "keydown" });
    document.addEventListener("click", (ev) => {
      if (!this._swallow) return;
      this._swallow = false;
      ev.stopPropagation();
    }, { capture: true });
    this._bar_fit = null; // BarFit, once the bar is placed
    new ResizeObserver(() => {
      const bar = this.dom.querySelector(":scope > .bar");
      if (!bar || this._bar_fit) return;
      this._bar_fit = new BarFit(bar);
      new MutationObserver(() => this._place_search(bar)).observe(bar, { attributes: true, attributeFilter: ["class"] });
    }).observe(this.dom);
    new MutationObserver(() => this._place_search(this.dom.querySelector(":scope > .bar"))).observe(this.dom, { childList: true });
    this._at = "";
    this._entry = node.AT`entry`;
    this._leaving = false; // history.back() called, its popstate not here yet
    this._url_timer = 0; // 0: no rewrite waits
    window.addEventListener("popstate", () => this._report_address());
    this._overlays = new Map(); // placed element -> the shadow node it belongs under
    this.dom.dataset.live = node.AT`live` ?? "1";
    this.dom.dataset.machines = node.AT`machines`; // past one, each line shows its host
    this.dom.dataset.dashboard = node.AT`dashboard`; // log: the lines and their strip; channels, squares: that dashboard in their place
    this._sweep = { swept: "", hits: "" }; // the lines' read in progress, for the strip
    this.dom.A({
      "change:view": (ev) => this._follow_view(ev.detail[1]),
      "change:go_back": () => this._go_back(),
      "change:host": (ev) => this._show_host(ev.detail[0]),
      "change:search_mode": () => this._paint_modes(),
      "change:search_mode_title": () => this._paint_modes(),
      "change:dashboard": (ev) => { this.dom.dataset.dashboard = ev.detail[0]; },
      "change:live": (ev) => { this.dom.dataset.live = ev.detail[0]; },
      "change:machines": (ev) => { this.dom.dataset.machines = ev.detail[0]; },
      "change:swept": (ev) => this._relay_sweep(ev),
      "change:hits": (ev) => this._relay_sweep(ev),
    });
    this.node.A({
      ninja_visible: (ev) => {
        ev.done();
        const ninja = ev.target;
        const visible = this._split_row_times(ev.detail.elements, ninja.AT`area_from`, ninja.AT`area_to`);
        // the row a quarter screen down: where ScrollNinja lands a Seek, so a reload stays put
        const anchor = visible[Math.min(Math.floor(ev.detail.rows / 4), visible.length - 1)];
        this._at = ninja.AT`follow` === "1" || !anchor ? "" : anchor.dataset.ts;
        this._schedule_url_write();
        const strip = this.dom.querySelector(":scope > .HistogramRender");
        if (strip && visible.length)
          strip.dispatchEvent(new CustomEvent("visible_lines", { detail: [visible[0].dataset.ts, visible.at(-1).dataset.ts] }));
        this._place_overlays();
      },
      ninja_select: (ev) => {
        ev.done();
        this._ninja_selection = ev.detail;
        this._refresh_search_button();
      },
      search_submit: (ev) => {
        ev.done();
        this.node.QE("send_message", [`<search text="${_xml_attr(ev.detail)}">#${this.node.AT`id`}</search>`]);
      },
      search_changed: (ev) => {
        ev.done();
        const pattern = search_pattern(ev.detail.text, ev.detail.regex);
        for (const el of this.dom.querySelectorAll(".ninja-rows > .row:not([hidden])"))
          if (el.ninja_row) paint_message(el.children[2], el.ninja_row.AT`msg`, pattern);
      },
      histogram_jump: (ev) => {
        ev.done();
        this.node.QE("send_message", [`<jump at="${ev.detail}">#${this.node.AT`id`}</jump>`]);
      },
      row_menu: (ev) => {
        ev.done();
        this._open_menu(ev.target, ev.detail.x, ev.detail.y);
      },
      user_click: (ev) => {
        ev.done();
        if (ev.target.closest("panel")) return; // a form's: FormPanel sent it, its fields' values first
        this.node.QE("send_message", [`<click>${this._compose_path(ev.target)}</click>`]);
      },
      user_value: (ev) => {
        ev.done();
        this.node.QE("send_message", [`<value v="${_xml_attr(ev.detail)}">${this._compose_path(ev.target)}</value>`]);
      },
    });
  }

  // the ScrollNinja's swept= and hits= while it reads, on to the strip
  _relay_sweep(ev) {
    if (!ev.target.classList.contains("ScrollNinjaRender")) return;
    this._sweep[ev.type.slice("change:".length)] = ev.detail[0];
    this.dom.querySelector(":scope > .HistogramRender")?.dispatchEvent(new CustomEvent("sweep", { detail: { ...this._sweep } }));
  }

  // host= in the corner and the tab's title
  _show_host(host) {
    this._host.textContent = host;
    if (host) document.title = `${host} — Journalist`;
  }

  // the selection's button: what search_mode= says now
  _paint_modes() {
    for (const span of this.dom.querySelectorAll(".search-mode")) paint_mode(span, this.node);
  }

  _refresh_search_button() {
    this._show_search_button(this._ninja_selection ?? this._read_detail_selection());
  }

  // {text, rect} of a selection inside one text block of a detail, with no line break; null otherwise
  _read_detail_selection() {
    const selection = document.getSelection();
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) return null;
    const range = selection.getRangeAt(0);
    const block = (n) => (n.nodeType === Node.ELEMENT_NODE ? n : n.parentElement)
      ?.closest(".DetailRender .detail-message, .DetailRender .detail-catalog, .DetailRender .detail-value");
    const start = block(range.startContainer);
    if (!start || start !== block(range.endContainer) || !this.dom.contains(start)) return null;
    const text = range.toString();
    if (!text.trim() || /[\r\n]/.test(text)) return null;
    return { text, rect: range.getBoundingClientRect() };
  }

  // above the selection's end; under it when the line is the top one
  _show_search_button(selected) {
    this._search_button.hidden = !selected;
    if (!selected) return;
    const { text, rect } = selected;
    // the same selection: left as it is — rebuilt between press and release, a click on it never fires
    const key = `${text}|${rect.left}|${rect.top}|${rect.right}`;
    if (key === this._search_button_key) return;
    this._search_button_key = key;
    this._search_button.dataset.text = text;
    this._search_button.title = `search for “${text}”`;
    const words = QC("span");
    words.textContent = `search “${text.length > 24 ? `${text.slice(0, 23)}…` : text}”`;
    const mode = QC("span.search-mode");
    paint_mode(mode, this.node);
    this._search_button.replaceChildren(mode, words); // [RAM 459 MiB] search “…”
    const host = this.dom.getBoundingClientRect();
    const [width, height] = [this._search_button.offsetWidth, this._search_button.offsetHeight];
    const above = rect.top - host.top - height - 2;
    this._search_button.style.top = `${above >= 0 ? above : rect.bottom - host.top + 2}px`;
    this._search_button.style.left = `${Math.max(0, Math.min(rect.right - host.left - width, host.width - width - 4))}px`;
  }

  // a compact bar holds the search field in the search button's place, not a row of its
  // own; page layout only — the node stays where the server put it
  _place_search(bar) {
    const field = this.dom.querySelector(".searchbar");
    if (!bar || !field) return;
    const compact = bar.classList.contains("compact");
    if (compact && field.parentElement !== bar) bar.querySelector(".ToggleRender").after(field);
    if (!compact && field.parentElement === bar) bar.after(field);
  }

  // #id/seg/...: a segment is a node's name=, else its index as [N]
  _compose_path(target) {
    const path = [];
    for (let n = target; n !== this.node; n = n.parentElement) {
      path.unshift(n.AT`name` ?? `[${Array.prototype.indexOf.call(n.parentElement.children, n)}]`);
    }
    return `#${this.node.AT`id`}/${path.join("/")}`;
  }

  place_views(ev) {
    if (ev.target === this.node) return super.place_views(ev);
    ev.done();
    for (const view of ev.detail.child_views) {
      if (!view.dom) continue;
      this._overlays.set(view.dom, ev.target);
      this.dom.append(view.dom);
    }
    ev.resolve();
    requestAnimationFrame(() => this._place_overlays());
  }

  // Under its row, or over it in the lower half; one layout read per overlay.
  _place_overlays() {
    const pool = [...this.dom.querySelectorAll(".ninja-rows > .row:not([hidden])")];
    const box = this.dom.getBoundingClientRect();
    for (const [el, row] of this._overlays) {
      if (!row.isConnected || !el.isConnected) {
        el.remove();
        this._overlays.delete(el);
        continue;
      }
      const line = pool.find((p) => p.ninja_row === row);
      el.hidden = !line;
      if (!line) continue;
      const at = line.getBoundingClientRect();
      const below = at.bottom - box.top < box.height / 2;
      el.style.top = below ? `${at.bottom - box.top + 2}px` : "";
      el.style.bottom = below ? "" : `${box.bottom - at.top + 2}px`;
    }
  }

  _split_row_times(elements, area_from, area_to) {
    const visible = elements.filter((row) => row.dataset.ts);
    // the rows, not their times: a burst shares one ts, and each repaint writes the full stamp
    const key = `${area_from}|${area_to}|${visible.map((row) => row.ninja_row.AT`name`).join(",")}`;
    if (key === this._split_key) return visible;
    this._split_key = key;
    const parts = visible.map((row) => time_parts(row.dataset.ts));
    const n = cut_units(area_from, area_to, parts);
    this._corner_time.textContent = parts.length ? corner(parts[0], n) : "";
    visible.forEach((row, i) => { row.querySelector(".col-ts").textContent = remainder(parts[i], n); });
    return visible;
  }

  // replaceState once the view settles: browsers throttle rapid calls (Safari throws)
  _schedule_url_write() {
    clearTimeout(this._url_timer);
    this._url_timer = setTimeout(() => this._write_url(this.node.AT`view`), 400);
  }

  _write_url(view) {
    this._url_timer = 0;
    const params = new URLSearchParams(view || "");
    if (this._at && !params.has("open")) params.set("top", new Date(Number(this._at) / 1000).toISOString());
    history.replaceState(history.state, "", this._address_of(params.toString()));
    window.show_text_address?.(); // journal.html's
  }

  _address_of(query) {
    return location.pathname + (query ? `?${query}` : "");
  }

  // a new entry: the one left first gets the rewrite it still waits for
  _follow_view(view_before) {
    if (this.node.AT`entry` !== this._entry) {
      this._entry = this.node.AT`entry`;
      if (this._url_timer) {
        clearTimeout(this._url_timer);
        this._write_url(view_before);
      }
      history.pushState({ opened_here: true }, "", this._address_of(this.node.AT`view`));
      window.show_text_address?.();
    }
    this._schedule_url_write();
  }

  // the rewrite scheduled: a refused address gives way to the view that stayed
  _report_address() {
    this._leaving = false;
    this.node.QE("send_message", [`<page_address query="${_xml_attr(location.search.slice(1))}">#${this.node.AT`id`}</page_address>`]);
    this._schedule_url_write();
  }

  _go_back() {
    if (this._leaving || !history.state?.opened_here) return;
    this._leaving = true;
    history.back();
  }

  _open_menu(row, x, y) {
    const choices = [
      ["_HOSTNAME", "machine", Number(this.node.AT`machines`) > 1 ? row.AT`host` : ""],
      ["SYSLOG_IDENTIFIER", "identifier", row.AT`ident`],
      ["_SYSTEMD_UNIT", "unit", row.AT`unit`],
    ];
    this._menu.replaceChildren(...choices.filter(([, , value]) => value).flatMap(([field, label, value]) =>
      [["filter", "add to filter"], ["exclude", "exclude"]].map(([mode, verb]) => {
        const item = QC("div.row-menu-item");
        item.textContent = `${verb} ${label} ${value}`;
        item.dataset.mode = mode;
        item.addEventListener("click", (e) => {
          e.stopPropagation();
          this._menu.hidden = true;
          this.node.QE("send_message", [
            `<line_pick mode="${mode}" field="${field}" value="${_xml_attr(value)}">#${this.node.AT`id`}</line_pick>`,
          ]);
        });
        return item;
      })));
    this._menu.hidden = false;
    // kept inside the viewport: flipped above the click when it would run off the bottom,
    // shifted left when it would run off the right
    const box = this.dom.getBoundingClientRect();
    const { width, height } = this._menu.getBoundingClientRect();
    const view = document.documentElement;
    const left = Math.max(0, Math.min(x, view.clientWidth - width));
    const top = y + height > view.clientHeight ? Math.max(0, y - height) : y;
    this._menu.style.left = `${left - box.left}px`;
    this._menu.style.top = `${top - box.top}px`;
  }
}

// ChipsRender — <chips title=>: a heading, then the chips.
export class ChipsRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    const heading = QC("span.chips-title");
    heading.textContent = node.AT`title`;
    this.children = QC("div.chips-list");
    this.dom.append(heading, this.children);
  }
}

// ChipRender — <chip title= on=>: its title, pressed while on="1".
export class ChipRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    const [text, short] = [build_bar_text(node.AT`title`), build_bar_short(node.AT`short` ?? "")];
    const key = build_key_label(node.AT`accel`);
    this.dom.replaceChildren(key, text, short);
    const show_title = () => { this.dom.title = compose_bar_title(node, node.AT`title`); };
    show_title();
    this.dom.dataset.on = node.AT`on`;
    this.dom.A({
      "change:accel": (ev) => { key.textContent = ev.detail[0]; show_title(); },
      "change:on": (ev) => { this.dom.dataset.on = ev.detail[0]; },
      "change:title": (ev) => { text.textContent = ev.detail[0]; show_title(); },
      "change:tip": show_title,
      "change:short": (ev) => { short.textContent = ev.detail[0]; },
      click: () => this.node.QE("user_click", {}),
    });
  }
}

// DropdownRender — <dropdown title= summary= progress= kind= open=>: a button and,
// while the server says open="1", a window over the content it built. The button
// reports a click on this node; the server decides what opens or closes.
// kind=range labels itself from since=/until= in the browser's zone; kind=help is its
// title alone; kind=cycle never opens.
export class DropdownRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    this._button = QC("div.dropdown-button");
    this._window = QC("div.dropdown-window");
    this._progress = QC("span.dropdown-progress");
    this._head = QC("div.dropdown-head");
    this._head.append(this._progress);
    this.children = QC("div.dropdown-body");
    this._window.append(this._head, this.children);
    this.dom.append(this._button, this._window);
    this.nav_element = this._button;
    this.type_field = null; // the <filter>'s field, once placed
    this._text = ""; // what the filter holds
    this.dom.dataset.kind = node.AT`kind` || "";
    this.dom.dataset.status = node.AT`status` ?? "";

    this._button.addEventListener("click", (ev) => { ev.stopPropagation(); this.node.QE("user_click", {}); });
    window.addEventListener("resize", () => this._fit_window());
    // options arrive inside their own container, after this view's place_views
    new MutationObserver(() => this._apply_filter()).observe(this.children, { childList: true, subtree: true });
    this.node.A({
      filter_text: (ev) => {
        ev.done();
        this._text = ev.detail.toLowerCase();
        this._apply_filter();
      },
    });
    this.dom.A({
      "change:open": () => this._show_open_state(),
      "change:summary": () => this._draw_button_label(),
      "change:status": () => { this.dom.dataset.status = this.node.AT`status`; },
      "change:progress": () => this._draw_button_label(),
      "change:tip": () => this._draw_button_label(),
      "change:since": () => this._draw_button_label(),
      "change:until": () => this._draw_button_label(),
    });
    this._show_open_state();
  }

  _draw_button_label() {
    const summary = this.dom.dataset.kind === "range"
      ? range_summary(Number(this.node.AT`since`), Number(this.node.AT`until`))
      : this.node.AT`summary`;
    const [title, short] = [this.node.AT`title`, this.node.AT`short`];
    if (this.dom.dataset.kind === "help") {
      this._button.title = compose_bar_title(this.node, "");
      return this._button.replaceChildren(title);
    }
    const label = [title, summary].filter(Boolean).join(": ");
    this._button.title = compose_bar_title(this.node, label);
    this._button.replaceChildren(build_key_label(this.node.AT`accel`), build_bar_text(`${label} ▾`),
      build_bar_short(short ? `${[short, summary].filter(Boolean).join(": ")} ▾` : ""));
    const progress = this.node.AT`progress`;
    this._progress.textContent = progress ? `counting ${progress}` : "";
  }

  _show_open_state() {
    const open = this.node.AT`open` === "1";
    this._window.hidden = !open;
    this.dom.dataset.open = open ? "1" : "0";
    this._draw_button_label();
    if (open) requestAnimationFrame(() => this._fit_window());
  }

  // shifted sideways to stay inside the window; a window narrower than it: capped by CSS
  _fit_window() {
    if (this._window.hidden) return;
    this._window.style.translate = "";
    const r = this._window.getBoundingClientRect();
    const margin = 8;
    const right = Math.min(0, window.innerWidth - margin - r.right);
    const dx = r.left + right < margin ? margin - r.left : right;
    this._window.style.translate = `${dx}px 0`;
  }

  place_views(ev) {
    const filter = ev.detail.child_views.find((v) => v instanceof FilterRender);
    if (filter) {
      this.type_field = filter.nav_element;
      this._text = "";
    }
    super.place_views(ev);
  }

  _apply_filter() {
    for (const opt of this.children.querySelectorAll(".OptRender")) {
      opt.hidden = this._text !== "" && !opt.title.toLowerCase().includes(this._text);
    }
  }
}

// HelpRender — <help> of <section icon= title=> of <point text= href=>, then <about> of
// <line text=>: drawn once from its children, which render nothing themselves.
// href=: a link after the text, shown whole, at the address this page was opened by.
// ICONS  beside the credits, the tab's icons (journal.html's Favicon): a click picks one,
//        a click on the logo the next. Mouse only, no keyboard stops
export class HelpRender extends DivView {
  place_views(ev) {
    ev.done();
    ev.resolve();
    const sections = QC("div.help-sections");
    for (const section of this.node.querySelectorAll(":scope > section")) {
      const block = QC("section.help-section");
      block.dataset.name = section.AT`name`;
      const head = QC("h3.help-title");
      const icon = QC("span.help-icon");
      icon.textContent = section.AT`icon`;
      head.append(icon, section.AT`title`);
      const list = QC("ul.help-points");
      for (const point of section.children) {
        const item = QC("li");
        item.textContent = point.AT`text`;
        if (point.AT`href`) {
          const link = QC("a.help-link");
          link.href = point.AT`href`;
          link.target = "_blank";
          link.textContent = link.href;
          item.append(" ", link);
        }
        list.append(item);
      }
      block.append(head, list);
      sections.append(block);
    }
    const about = QC("div.help-about");
    const logo = QC("div.help-logo");
    logo.title = "Change this tab's icon";
    logo.addEventListener("click", (ev) => {
      ev.stopPropagation();
      favicon.show_next_icon();
      this._mark_icon();
    });
    const credits = QC("div.help-credits");
    for (const line of this.node.querySelectorAll(":scope > about > line")) {
      const text = QC("div");
      text.textContent = line.AT`text`;
      credits.append(text);
    }

    this._icons = QC("div.help-icons");
    for (const name of Favicon.NAMES) {
      const icon = QC("div.help-favicon");
      icon.dataset.name = name;
      icon.title = "Use this icon for the tab";
      icon.style.backgroundImage = `url("assets/icons/${name}.svg")`;
      icon.addEventListener("click", (ev) => {
        ev.stopPropagation();
        favicon.pick_icon(name);
        this._mark_icon();
      });
      this._icons.append(icon);
    }
    this._mark_icon();

    about.append(logo, credits, this._icons);
    this.dom.replaceChildren(sections, about);
  }

  _mark_icon() {
    for (const icon of this._icons.children) icon.dataset.on = icon.dataset.name === favicon.name ? "1" : "0";
  }
}

// SquareMenuButton — a square's <action menu=>: its menu opens under it, their right edges in line.
export class SquareMenuButton extends MenuButton {
  open_menu(menu) {
    menu.open_under(this.dom, this.node);
  }
}

// TabRender — <tab title= on=>, a channel's <action title= accel=>: its title, pressed while on="1"; reports a click.
export class TabRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    const accel = QC("span.accel-label");
    accel.textContent = node.AT`accel` ?? "";
    const title = QC("span");
    title.textContent = node.AT`title`;
    this.dom.replaceChildren(accel, title);
    this.dom.dataset.name = node.AT`name` ?? "";
    this.dom.dataset.on = node.AT`on` ?? "";
    this.dom.A({
      "change:title": (ev) => { title.textContent = ev.detail[0]; },
      "change:on": (ev) => { this.dom.dataset.on = ev.detail[0]; },
      click: (ev) => { ev.stopPropagation(); this.node.QE("user_click", {}); },
    });
  }
}

// BackdropRender — <backdrop>: under the bar, over the lines, while a dropdown is
// open; a click on it is reported like any other node's.
export class BackdropRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    this.dom.A({ click: (ev) => { ev.stopPropagation(); this.node.QE("user_click", {}); } });
  }
}

// OptRender — <opt title= count= on= kind= color=>: title and line count ("" counting, absent none),
// pressed while on="1"; color= a channel's level;
// kind="group" the source list's values of one shape (session-*.scope), one row that picks nothing.
export class OptRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    this.dom.title = node.AT`title`;
    this.dom.dataset.kind = node.AT`kind` ?? "";
    const name = QC("span.opt-title");
    name.textContent = node.AT`title`;
    this._count = QC("span.opt-count");
    this.dom.append(name, this._count);
    this._draw_count_state();
    this.dom.A({
      "change:on": () => this._draw_count_state(),
      "change:count": () => this._draw_count_state(),
      "change:status": () => this._draw_count_state(),
      click: (ev) => { ev.stopPropagation(); this.node.QE("user_click", {}); },
    });
  }

  _draw_count_state() {
    this.dom.dataset.on = this.node.AT`on`;
    this.dom.dataset.status = this.node.AT`status` ?? "";
    const count = this.node.AT`count`;
    this._count.textContent = count === "" ? "…" : count ? Number(count).toLocaleString() : "";
    this.dom.dataset.empty = count === "0" ? "1" : "0";
  }
}

// LevelSectionRender — <level title= color= open= count=>: a level's heading over its squares;
// a click on the heading reports one on the node, the server folds it. drop=: the heading and
// the squares under it take a carried square.
export class LevelSectionRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    const head = QC("div.level-head");
    const title = QC("span.level-title");
    title.textContent = node.AT`title`;
    this._count = QC("span.level-count");
    head.append(title, this._count);
    this.children = QC("div.level-squares");
    this.dom.append(head, this.children);
    this.nav_element = head;
    this.dom.dataset.color = node.AT`color`;
    this._show_state();
    this.dom.A({
      "change:open": () => this._show_state(),
      "change:count": () => this._show_state(),
    });
    head.addEventListener("click", (ev) => { ev.stopPropagation(); this.node.QE("user_click", {}); });
    accept_drops(this.dom, node);
  }

  _show_state() {
    this.dom.dataset.open = this.node.AT`open`;
    const count = this.node.AT`count`;
    this._count.textContent = count === "1" ? "1 channel" : `${count} channels`;
  }
}

const _HOURS_HEIGHT = 30; // the chart's units: 4 wide an hour, this high

// a bar's colour group by its hour's level; a level in none of them is calm
const _BAR_GROUPS = {
  emerg: "alarm",
  alert: "alarm",
  crit: "alarm",
  err: "alarm",
  warning: "warning",
  good: "good",
};

// the bars of one colour group as one path, lines per hour √ scaled as the histogram's: a quiet hour beside a storm shows
function compose_hours_path(hours, groups, group) {
  const highest = Math.sqrt(Math.max(...hours, 1));
  return hours.map((lines, i) => {
    if (groups[i] !== group) return "";
    const height = (Math.sqrt(lines) / highest) * _HOURS_HEIGHT;
    return `M${i * 4} ${_HOURS_HEIGHT}v${-height}h3v${height}z`;
  }).join("");
}

// ChannelSquareRender — <channel title= status= current= new= day= total= hours= hour_levels=> in <squares>: its name, the big
// count, the last 24 hours as bars, the total. BIG: the new lines; a built-in one has no new=, its day's.
// "" is not counted yet: "…". data-active: it has new lines, its status colour at full strength.
// BARS: each in its own hour's colour, history; the border and the background are status=, the state now.
// drag=: carried onto another level. An <action> of it is placed beside its name; a click there is its own.
// archived=1: no figures, it is not counted.
export class ChannelSquareRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    this._title = QC("div.square-title");
    this._count = QC("span.square-count");
    this._unit = QC("span.square-unit");
    const figure = QC("div.square-figure");
    figure.append(this._count, this._unit);
    const chart = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    chart.setAttribute("class", "square-chart");
    chart.setAttribute("viewBox", `0 0 95 ${_HOURS_HEIGHT}`);
    chart.setAttribute("preserveAspectRatio", "none");
    this._bars = ["calm", "good", "warning", "alarm"].map((group) => {
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("class", `bars-${group}`);
      chart.append(path);
      return { group, path };
    });
    this._total = QC("div.square-total");
    this.children = QC("span.square-actions");
    const head = QC("div.square-head");
    head.append(this._title, this.children);
    this.dom.append(head, figure, chart, this._total);
    this._draw_square();
    const redraw = () => this._draw_square();
    this.dom.A({
      "change:title": redraw,
      "change:status": redraw,
      "change:current": redraw,
      "change:new": redraw,
      "change:day": redraw,
      "change:total": redraw,
      "change:hours": redraw,
      "change:hour_levels": redraw,
      click: (ev) => {
        ev.stopPropagation();
        if (!this.children.contains(ev.target)) this.node.QE("user_click", {});
      },
    });
    offer_drags(this.dom, node, () => focus_path(node));
  }

  _draw_square() {
    const node = this.node;
    const [title, day, total, hours, fresh] = [node.AT`title`, node.AT`day`, node.AT`total`, node.AT`hours`, node.AT`new`];
    const short = (count) => (count === "" ? "…" : fixed_format(Number(count)).trim());
    const whole = (count) => (count === "" ? "…" : Number(count).toLocaleString());
    const built_in = fresh === null;
    this._title.textContent = title;
    this.dom.dataset.archived = node.AT`archived`;
    this.dom.dataset.current = node.AT`current`;
    this.dom.dataset.status = node.AT`status`;
    if (node.AT`archived` === "1") {
      this._unit.textContent = "archived";
      this.dom.title = `${title}\narchived: not counted until restored`;
      return;
    }
    this._count.textContent = short(built_in ? day : fresh);
    this._unit.textContent = built_in ? "in 24 h" : "new";
    this._total.textContent = `${short(total)} total`;
    const lines = hours ? hours.split(" ").map(Number) : [];
    const levels = node.AT`hour_levels`.split(",");
    const groups = lines.map((_, i) => _BAR_GROUPS[levels[i]] ?? "calm");
    for (const { group, path } of this._bars) path.setAttribute("d", compose_hours_path(lines, groups, group));
    this.dom.title = [
      title,
      ...(built_in ? [] : [`new since you last opened it: ${whole(fresh)}`]),
      `last 24 hours: ${whole(day)}`,
      `total: ${whole(total)}`,
      ...(node.AT`status` ? [`status now: ${node.AT`status`}`] : []),
    ].join("\n");
    this.dom.dataset.active = Number(fresh) > 0 ? "1" : "0";
  }
}

// a drag that selects text over a line ends in a click on it: that click selected,
// it asks for nothing
const _has_text_selection = () => !window.getSelection().isCollapsed;

// JournalRowPainter — journal.html's --ninja-paint for ScrollNinja's pooled rows:
// local time, the machine, ident[pid] (a click on either asks for the row menu), the message with its
// terminal colours; a click elsewhere on the line reports a click on its <row>.
// paint() sets every field, so a reused element keeps nothing.
export class JournalRowPainter {
  create() {
    const el = QC("div.row.JournalRowRender");
    const host = QC("span.col-host");
    const ident = QC("span.col-ident");
    el.append(QC("span.col-ts"), host, ident, QC("span.col-msg"));
    el.addEventListener("click", (ev) => {
      ev.stopPropagation();
      if (!_has_text_selection()) el.ninja_row.QE("user_click", {});
    });
    for (const name of [host, ident]) {
      name.addEventListener("click", (ev) => {
        ev.stopPropagation();
        if (!_has_text_selection()) el.ninja_row.QE("row_menu", { x: ev.clientX, y: ev.clientY });
      });
    }
    return el;
  }

  paint(el, row) {
    const [ts, host, ident, msg] = el.children;
    ts.textContent = remainder(time_parts(row.AT`ts`), 0);
    host.textContent = row.AT`host`;
    ident.textContent = row.AT`pid` ? `${row.AT`ident`}[${row.AT`pid`}]` : row.AT`ident`;
    ident.title = row.AT`unit` ? `unit ${row.AT`unit`}` : "";
    const field = row.closest("journalist")?.querySelector(":scope > searchbar > search");
    const search = `${field?.getAttribute("regex")}${field?.getAttribute("text")}`;
    if (search !== this._search) {
      this._search = search;
      this._pattern = search_pattern(field?.getAttribute("text"), field?.getAttribute("regex") === "1");
    }
    paint_message(msg, row.AT`msg`, this._pattern);
    el.dataset.ts = row.AT`ts`;
    el.dataset.prio = row.AT`prio`;
    el.dataset.mark = row.AT`mark` ?? "";
  }
}

const _MONTH_NAMES = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];
const pad_two_digits = (n) => String(n).padStart(2, "0");
const format_short_time = (d) => `${_MONTH_NAMES[d.getMonth()]} ${pad_two_digits(d.getDate())} ${pad_two_digits(d.getHours())}:${pad_two_digits(d.getMinutes())}`;

// the time dropdown's label: since / until in µs, 0 no bound, in the browser's zone
export function range_summary(since, until) {
  const from = since ? new Date(since / 1000) : null;
  const to = until ? new Date(until / 1000) : null;
  if (from && to) return `${format_short_time(from)} → ${format_short_time(to)}`;
  if (from) return `since ${format_short_time(from)}`;
  if (to) return `until ${format_short_time(to)}`;
  return "all";
}


// PositionRender — <position before= total= progress=>: ≈line before+1 of total and
// the percentage, counted per minute by the census over the channel, boot and priority
// choice; while the census pass runs, a bar behind the text fills to progress=.
export class PositionRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    this.dom.title = "counted per minute over the channel, boot and priority choice; picks, exclusions and the time range are not counted";
    this.dom.A({
      "change:before": () => this._draw_line_text(),
      "change:total": () => this._draw_line_text(),
      "change:progress": () => this._draw_progress(),
    });
    this._draw_line_text();
    this._draw_progress();
  }

  _draw_progress() {
    const progress = Number(this.node.AT`progress`);
    this.dom.style.setProperty("--counted", `${progress}%`);
    this.dom.dataset.counting = progress < 100 ? "1" : "0";
  }

  _draw_line_text() {
    const before = Number(this.node.AT`before`), total = Number(this.node.AT`total`);
    this.dom.textContent = total
      ? `≈line ${(before + 1).toLocaleString()} of ${total.toLocaleString()} · ${Math.round((100 * before) / total)}%`
      : "";
  }
}

// the fields fold as last left: open for one line, open for the next
let _fields_open = false;

// DetailRender — <detail> over its <catalog> and <field name=> texts and <close>,
// under a <row>: a window titled as journalctl prints the line (time, host,
// ident[pid]) plus the unit, × reporting a click on <close>. The body is what
// journalctl -x shows: the message in full (wrapped, its colours decoded), then the
// catalog's explanation; every field waits in a fold below, a pick="1" field's name a
// filter pick of its value. Where it sits is
// JournalistRender's: the placement bubbles there from the row.
export class DetailRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    this.dom.addEventListener("click", (ev) => ev.stopPropagation());
    this.dom.addEventListener("wheel", (ev) => ev.stopPropagation());
  }

  place_views(ev) {
    ev.done();
    ev.resolve();
    this._build_window();
  }

  _build_window() {
    const row = this.node.parentElement;
    const fields = [...this.node.children].filter((f) => f.tagName === "FIELD").map((f) => [f.AT`name`, f.textContent, f.AT`pick` === "1"]);
    const field = (wanted) => fields.find(([name]) => name === wanted)?.[1];
    const title = QC("span.detail-title");
    title.textContent = [
      remainder(time_parts(row.AT`ts`), 0),
      field("_HOSTNAME"),
      row.AT`pid` ? `${row.AT`ident`}[${row.AT`pid`}]` : row.AT`ident`,
      row.AT`unit`,
    ].filter(Boolean).join(" · ");
    const close = QC("span.detail-close");
    close.textContent = "×";
    close.title = "close";
    const button = this.node.querySelector(":scope > close");
    close.addEventListener("click", (ev) => { ev.stopPropagation(); button.QE("user_click", {}); });
    const head = QC("div.detail-head");
    head.append(title, close);
    const body = QC("div.detail-body");
    const msg = QC("pre.detail-message");
    msg.append(ansi_fragment(field("MESSAGE") ?? ""));
    body.append(msg);
    const catalog = this.node.querySelector(":scope > catalog");
    if (catalog) {
      const catalog_text = QC("pre.detail-catalog");
      catalog_text.textContent = catalog.textContent;
      body.append(catalog_text);
    }
    const fold = QC("details.detail-more");
    fold.open = _fields_open;
    fold.addEventListener("toggle", () => { _fields_open = fold.open; });
    const summary = QC("summary");
    const other_fields = fields.filter(([name]) => name !== "MESSAGE");
    summary.textContent = `fields (${other_fields.length})`;
    const table = QC("div.detail-fields");
    const journalist = this.node.closest("journalist");
    for (const [name, value, pickable] of other_fields) {
      const k = QC("span.detail-name");
      k.textContent = name;
      if (pickable) {
        k.classList.add("pickable");
        k.title = `add ${name}=${value} to the filter`;
        k.addEventListener("click", () => journalist.QE("send_message", [
          `<line_pick mode="filter" field="${name}" value="${_xml_attr(value).replace(/[\t\n\r]/g, (c) => `&#${c.charCodeAt(0)};`)}">#${journalist.AT`id`}</line_pick>`,
        ]));
      }
      const v = QC("span.detail-value");
      v.textContent = value;
      table.append(k, v);
    }
    fold.append(summary, table);
    body.append(fold);
    this.dom.replaceChildren(head, body);
  }
}

// NotesRender — <notes title=>: the window of a channel's notes, its head with the title. It
// places its children, each drawn by its own view: <action> and <close> in the head, the <note>s and the
// approval's form in the body, which scrolls. A press outside is the <backdrop>'s.
export class NotesRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    const title = QC("span.notes-title");
    title.textContent = `Notes · ${node.AT`title`}`;
    this._head = QC("div.notes-head");
    this._head.append(title);
    this.children = QC("div.notes-body");
    this.dom.append(this._head, this.children);
    this.dom.addEventListener("click", (ev) => ev.stopPropagation());
  }

  place_views(ev) {
    const in_head = (view) => ["ACTION", "CLOSE"].includes(view.node.tagName);
    for (const view of ev.detail.child_views.filter(in_head)) this._head.append(view.dom);
    ev.detail.child_views = ev.detail.child_views.filter((view) => !in_head(view));
    super.place_views(ev);
  }
}

// CopyUrlRender — <action title= href=>: a click puts the whole address of href= on the clipboard and
// says so in the button.
export class CopyUrlRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    const url = new URL(node.AT`href`, document.baseURI).href;
    this.dom.textContent = node.AT`title`;
    this.dom.title = url;
    this.dom.addEventListener("click", (ev) => {
      ev.stopPropagation();
      this.dom.textContent = Q.clipboard(url) ? "copied" : "not copied";
    });
  }
}

// NoteRender — <note title= ts= user= host= ip= model= session= state=> over its text: the title, a
// fix note's state (data-state its colour), when it was written in the browser's zone (2026-12-24 02:24:21), who wrote it and from where, the text as it is, its <opt>s under it.
export class NoteRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    const title = QC("span.note-title");
    title.textContent = node.AT`title`;
    const state = QC("span.note-state");
    state.textContent = node.AT`state`;
    state.dataset.state = node.AT`state`;
    const time = QC("span.note-time");
    time.textContent = new Date(Number(node.AT`ts`) / 1000).toLocaleString("sv-SE");
    const head = QC("div.note-head");
    head.append(title, state, time);
    const writer = QC("div.note-writer");
    writer.textContent = node.AT`user`
      ? `${node.AT`user`}@${node.AT`host`} · ${node.AT`ip`} · ${node.AT`model`} · session ${node.AT`session`}`
      : "writer not recorded";
    const text = QC("pre.note-text");
    text.textContent = node.textContent;
    this.children = QC("div.note-choices");
    this.dom.append(head, writer, text, this.children);
  }
}

// NoteChoiceRender — a <note>'s <opt title= on=>: a choice it offered, on="1" the one the owner took.
export class NoteChoiceRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    this.dom.textContent = node.AT`title`;
    this.dom.dataset.on = node.AT`on`;
  }
}

// SearchRender — <search text= regex= error= draft=> over <regex> <close>, in the
// search bar: the field, its [.*] button (pressed while regex="1") and its [x], each
// reporting a click on its node. Enter submits search_submit, Esc submits "" (the
// bar closes); error= turns it red with the reason. The field takes focus when the
// bar opens, and draft="n:text" (keys typed on the lines) puts text in it.
// LEFT EMPTY  focus leaving the search bar, or a wheel anywhere, while the field and the
//             search are both empty submits "" too. The buttons keep the focus.
// a search's mode on the selection's button: search_mode= its text, search_mode_title=
// its tooltip; data-mode ram or scan for its colour (the RAM switch carries the progress)
function paint_mode(span, journalist) {
  const label = journalist?.getAttribute("search_mode") ?? "";
  span.textContent = label;
  span.title = journalist?.getAttribute("search_mode_title") ?? "";
  span.dataset.mode = label.startsWith("RAM") ? "ram" : "scan";
}

// progress "0".."1" as --fill, the share of its background filled; done: none
function paint_fill(el, progress) {
  const p = Number(progress ?? 1);
  el.dataset.loading = p < 1 ? "1" : "0";
  el.style.setProperty("--fill", `${Math.round(p * 100)}%`);
}

export class SearchRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    this._input = QC`<input type="text" class="search-input" placeholder="search" spellcheck="false">`;
    this._input.dataset.passKeys = "PageUp PageDown"; // the lines' while typing; Home and End stay the caret's
    this._regex = QC("span.search-regex");
    this._regex.textContent = ".*";
    this._regex.title = "regular expression";
    this._close = QC("span.search-close");
    this._close.textContent = "×";
    this._close.title = "close";
    for (const [button, name] of [[this._regex, "regex"], [this._close, "close"]]) {
      button.addEventListener("mousedown", (ev) => ev.preventDefault());
      button.addEventListener("click", (ev) => {
        ev.stopPropagation();
        this.node.querySelector(`:scope > ${name}`).QE("user_click", {});
      });
    }
    this.dom.append(this._input, this._regex, this._close);
    this.nav_element = this._input;
    this._input.A({
      "key:Enter": () => this.node.QE("search_submit", this._input.value),
      "key:Escape": () => { this._input.value = ""; this.node.QE("search_submit", ""); this._input.blur(); },
    });
    this._wheel = () => this._close_empty_search();
    document.addEventListener("wheel", this._wheel, { capture: true, passive: true });
    this.dom.A({
      "change:text": () => this._show_search_state(),
      "change:regex": () => this._show_search_state(),
      "change:error": () => this._show_search_state(),
      "change:draft": () => this._apply_draft(),
    });
    this._show_search_state();
    requestAnimationFrame(() => {
      if (!this.dom.isConnected) return; // closed before the frame
      const bar = this.dom.closest(".searchbar");
      // window switches take the focus too: only leaving it inside the page counts
      bar.addEventListener("focusout", (ev) => {
        if (document.hasFocus() && !bar.contains(ev.relatedTarget)) this._close_empty_search();
      });
      this._apply_draft() || this._input.focus();
    });
  }

  async destroy() {
    document.removeEventListener("wheel", this._wheel, { capture: true });
    return super.destroy();
  }

  _close_empty_search() {
    if (this._input.value === "" && (this.node.AT`text` ?? "") === "") this.node.QE("search_submit", "");
  }

  // true when a draft was taken
  _apply_draft() {
    const draft = this.node.AT`draft` ?? "";
    if (!draft || draft === this._last_draft) return false;
    this._last_draft = draft;
    // all typed so far: what this field has not had yet goes on at the caret
    const text = draft.slice(draft.indexOf(":") + 1);
    const fresh = text.slice(this._draft_length ?? 0);
    this._draft_length = text.length;
    if (document.activeElement === this._input) {
      this._input.setRangeText(fresh, this._input.selectionStart, this._input.selectionEnd, "end");
    } else {
      this._input.value = text;
      this._input.focus();
      this._input.setSelectionRange(text.length, text.length);
    }
    return true;
  }

  _show_search_state() {
    const text = this.node.AT`text` ?? "";
    if (document.activeElement !== this._input) this._input.value = text;
    const regex = this.node.AT`regex` === "1";
    const error = this.node.AT`error`;
    const cannot_mark = text && !search_pattern(text, regex);
    this.dom.dataset.error = error ? "1" : "0";
    this.dom.dataset.active = text ? "1" : "0"; // a search applied: a folded compact bar shows its line
    this._regex.dataset.on = regex ? "1" : "0";
    this._input.title = error || (cannot_mark ? "the browser cannot mark this regex; the filter still applies" : "");
    this.node.QE("search_changed", { text, regex });
  }
}

// a bar button's hover text: its key and full words, whatever the bar shortened, then its tip=
function compose_bar_title(node, words) {
  const heading = [node.AT`accel`, words].filter(Boolean).join(" · ");
  return [heading, node.AT`tip`].filter(Boolean).join("\n");
}

// "F1:" before a bar button's text, its accel=; nothing for a node without one
// a bar button's words: hidden while the bar is compact
function build_bar_text(text) {
  return Object.assign(QC("span.bar-text"), { textContent: text });
}

// its words with the server's short title: shown in their place once the bar shortens it
function build_bar_short(text) {
  return Object.assign(QC("span.bar-short"), { textContent: text });
}

function build_key_label(key) {
  const label = QC("span.key-label");
  label.textContent = key ?? "";
  return label;
}

// ExportRender — <export title= href=>: a link the browser opens in a new tab; href= the server's
export class ExportRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    const link = QC("a.export-link.dropdown-button", { href: node.AT`href`, target: "_blank", rel: "noopener" });
    link.textContent = node.AT`title`;
    link.title = node.AT`tip`;
    this.dom.replaceChildren(link);
    this.dom.A({ "change:href": (ev) => { link.href = ev.detail[0]; } });
  }
}

// ToggleRender — <toggle name= title= accel= tip= progress= on=>: a bar button, pressed
// while on="1"; reports a click. tip= its tooltip under the title; progress= 0..1 fills its
// background from the left (the RAM switch while its index builds).
export class ToggleRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    const text = build_bar_text(node.AT`title`);
    this.dom.replaceChildren(build_key_label(node.AT`accel`), text, build_bar_short(""));
    this.dom.dataset.name = node.AT`name`;
    // the RAM switch takes the browser's focus: the search bar it stands in stays open and unfolded
    if (node.AT`name` === "ram") this.dom.A({ "data-nav-focus": "", tabindex: "-1" });
    const paint = () => {
      text.textContent = node.AT`title`;
      this.dom.title = compose_bar_title(node, node.AT`title`);
      this.dom.dataset.on = node.AT`on`;
      paint_fill(this.dom, node.AT`progress`);
    };
    paint();
    this.dom.A({
      "change:on": paint,
      "change:title": paint,
      "change:tip": paint,
      "change:progress": paint,
      mousedown: (ev) => ev.preventDefault(), // the search field keeps the focus
      click: (ev) => {
        ev.stopPropagation();
        if (node.AT`name` !== "find") return this.node.QE("user_click", {});
        // the field folded away in a compact bar: the click unfolds it; the field on
        // screen: the server's close-and-clear
        const bar = this.dom.closest(".bar.compact");
        const folded = bar?.querySelector(":scope > .searchbar:not(:focus-within):not(:has(.SearchRender[data-active='1']))");
        if (folded) folded.querySelector(".search-input").focus();
        else this.node.QE("user_click", {});
      },
    });
  }
}

// HistogramRender — <histogram step=> over a <tape> of error, warning, rest: one bar
// per run of step seconds, stacked error at the bottom, across the whole width;
// height ∝ √lines, so a boot's burst does not flatten every other run.
// The lines on screen (visible_lines, from JournalistRender) are a marked span; a
// click reports histogram_jump with the run's start, in µs; hover titles the run.
// SWEEP  a read in progress (sweep, from JournalistRender): the time it has covered
//        shaded, a tick at each line it kept — where it is, which only grows.
// CATCH UP  the tape's first data_ready can fire before this view exists: its
//           already-applied columns are read from its component instead.
export class HistogramRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    this._canvas = QC("canvas.histogram-canvas");
    this._span_box = QC("div.histogram-shown");
    this._span_box.hidden = true;
    this.dom.append(this._canvas, this._span_box);
    this._columns = { _time: [] };
    this._span = null; // [from_us, to_us] of the lines on screen
    this._sweep = null; // {lo, hi, hits} µs of the read in progress; null when none
    this.node.A({
      data_ready: (ev) => {
        ev.done();
        this._columns = ev.detail;
        this._draw_strip();
      },
    });
    this.dom.addEventListener("visible_lines", (ev) => { this._span = ev.detail.map(Number); this._place_visible_span(); });
    this.dom.addEventListener("sweep", (ev) => {
      const [lo, hi] = ev.detail.swept.split(" ").map(Number);
      this._sweep = ev.detail.swept ? { lo, hi, hits: ev.detail.hits.split(" ").filter(Boolean).map(Number) } : null;
      this._draw_strip();
    });
    this._canvas.addEventListener("click", (ev) => {
      const i = this._find_run_index(ev);
      if (i >= 0) this.node.QE("histogram_jump", Math.round(this._columns._time[i] * 1e6));
    });
    this._canvas.addEventListener("mousemove", (ev) => { this._canvas.title = this._compose_run_title(this._find_run_index(ev)); });
    new ResizeObserver(() => this._draw_strip()).observe(this.dom);
    this._read_tape_columns();
  }

  async _read_tape_columns() {
    const tape = this.node.querySelector(":scope > tape");
    const com = await tape.com;
    if (com.seq > 0 && this._columns._time.length === 0) {
      this._columns = com.columns;
      this._draw_strip();
    }
  }

  _read_step() {
    return Number(this.node.AT`step`);
  }

  _find_run_index(ev) {
    const n = this._columns._time.length;
    const i = Math.floor((ev.offsetX / this._canvas.clientWidth) * n);
    return i >= 0 && i < n ? i : -1;
  }

  _compose_run_title(i) {
    if (i < 0) return "";
    const c = this._columns;
    const t = c._time[i];
    return `${format_histogram_time(t)} – ${format_histogram_time(t + this._read_step())} · ${c.error[i]} error · ${c.warning[i]} warning · ${c.rest[i]} other`;
  }

  _draw_strip() {
    const { width, height } = this._canvas.getBoundingClientRect();
    if (!width) return;
    const dpr = window.devicePixelRatio || 1;
    this._canvas.width = Math.round(width * dpr);
    this._canvas.height = Math.round(height * dpr);
    const ctx = this._canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, width, height);
    const c = this._columns;
    const n = c._time.length;
    if (!n) return;
    const cs = getComputedStyle(this.dom);
    const colors = ["error", "warning", "rest"].map((s) => [s, cs.getPropertyValue(`--histogram-${s}`)]);
    const totals = c._time.map((_, i) => c.error[i] + c.warning[i] + c.rest[i]);
    const scale = height / Math.sqrt(Math.max(...totals, 1));
    const w = width / n;
    for (let i = 0; i < n; i++) {
      // each layer's top at √(its running total): the stack keeps √ of the whole
      let below = 0;
      for (const [s, color] of colors) {
        if (!c[s][i]) continue;
        const bottom = Math.sqrt(below) * scale;
        below += c[s][i];
        ctx.fillStyle = color;
        ctx.fillRect(i * w, height - Math.sqrt(below) * scale, Math.max(w - (w > 3 ? 1 : 0), 1), Math.sqrt(below) * scale - bottom);
      }
    }
    if (this._sweep) this._draw_sweep(ctx, width, height, cs);
    this._place_visible_span();
  }

  _draw_sweep(ctx, width, height, cs) {
    const x = this._scale_x(width);
    const { lo, hi, hits } = this._sweep;
    ctx.fillStyle = cs.getPropertyValue("--histogram-swept");
    ctx.fillRect(x(lo), 0, Math.max(x(hi) - x(lo), 2), height);
    ctx.fillStyle = cs.getPropertyValue("--histogram-hit");
    for (const us of hits) ctx.fillRect(Math.min(Math.round(x(us)), width - 2), 0, 2, height);
  }

  // µs → px across the strip's runs, clamped to its ends
  _scale_x(width) {
    const times = this._columns._time;
    const first = times[0] * 1e6;
    const span = (times.at(-1) + this._read_step()) * 1e6 - first;
    return (us) => Math.min(Math.max((us - first) / span, 0), 1) * width;
  }

  _place_visible_span() {
    const times = this._columns._time;
    if (!this._span || !times.length) return;
    const first = times[0] * 1e6;
    const span = (times.at(-1) + this._read_step()) * 1e6 - first;
    const [a, b] = this._span.map((us) => Math.min(Math.max((us - first) / span, 0), 1));
    this._span_box.hidden = false;
    this._span_box.style.left = `${Math.min(a, b) * 100}%`;
    this._span_box.style.width = `max(2px, ${Math.abs(b - a) * 100}%)`;
  }
}

function format_histogram_time(s) {
  return new Date(s * 1000).toLocaleString(undefined, { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

// FilterRender — <filter>: an open dropdown's filter field. Its text stays here,
// reported up as filter_text on every edit (the dropdown hides what does not match) and
// to the server as user_value (the source list holds only the rows on screen: the server
// filters it); drawn under the tabs, over the options.
export class FilterRender extends DivView {
  constructor(node, cs, view_element, options) {
    super(node, cs, view_element, options);
    this._input = QC`<input type="text" class="dropdown-filter" placeholder="filter">`;
    this.dom.append(this._input);
    this.nav_element = this._input;
    this._input.addEventListener("input", () => {
      this.node.QE("filter_text", this._input.value);
      this.node.QE("user_value", this._input.value);
    });
  }
}

// BarFit — the bar shrinks only as far as it must, from the right: the line count goes,
// then right to left the buttons take their short titles, then right to left their keys
// only (data-fit). Every button at its key: the bar is compact.
// FIT  on a new width or new button words, inside the ResizeObserver / MutationObserver
//      callback — after layout, before paint: from full, one step at a time while an item
//      ends past the bar's edge, each measured by a forced layout. Only the result paints:
//      an IntersectionObserver reports after a paint, so each wrong try showed a frame.
const _FIT_RANK = {
  "": 0,
  short: 1,
  key: 2,
  gone: 3,
};

class BarFit {
  constructor(bar) {
    this.bar = bar;
    this.width = -1;
    this.words = "";
    new ResizeObserver(() => {
      if (bar.clientWidth === this.width) return; // compact changes the height only
      this.width = bar.clientWidth;
      this._fit_bar();
    }).observe(bar);
    new MutationObserver(() => {
      if (this._read_bar_words() !== this.words) this._fit_bar();
    }).observe(bar, { subtree: true, childList: true, characterData: true });
  }

  // what takes room or gives it: the buttons' keys and words, the line count's length (its digits
  // are tabular — a scroll changes them, not its width)
  _read_bar_words() {
    const words = [...this.bar.querySelectorAll(".key-label, .bar-text, .bar-short")].map((s) => s.textContent);
    return [...words, this.bar.querySelector(".PositionRender")?.textContent.length].join("|");
  }

  _fit_bar() {
    for (const el of this.bar.querySelectorAll("[data-fit]")) el.dataset.fit = "";
    this.bar.classList.remove("compact");
    while (this._is_overflowing() && this._shrink_one_step());
    this.words = this._read_bar_words();
  }

  // an item shown ends past the content edge; a compact bar wraps, nothing is past it
  _is_overflowing() {
    if (this.bar.classList.contains("compact")) return false;
    const edge = this.bar.getBoundingClientRect().right - parseFloat(getComputedStyle(this.bar).paddingRight);
    return [...this.bar.children].some((item) => item.getClientRects().length && item.getBoundingClientRect().right > edge + 0.5);
  }

  // the next step: the line count, then short titles right to left, then keys right to left
  _shrink_one_step() {
    const items = [...this.bar.children].reverse();
    const buttons = items.flatMap((item) => [...item.querySelectorAll(".bar-text")].map((t) => t.closest(".DropdownRender, .ChipRender, .ToggleRender")));
    // a button with no key (the RAM switch) keeps its words: folded to nothing it would vanish
    const with_keys = buttons.filter((b) => b.querySelector(".key-label")?.textContent);
    const queue = [
      ...items.filter((item) => item.matches(".PositionRender")).map((item) => [item, "gone"]),
      ...buttons.filter((b) => b.querySelector(".bar-short").textContent).map((b) => [b, "short"]),
      ...with_keys.map((b) => [b, "key"]),
    ];
    const step = queue.find(([el, level]) => _FIT_RANK[el.dataset.fit ?? ""] < _FIT_RANK[level]);
    if (!step) return false;
    step[0].dataset.fit = step[1];
    this.bar.classList.toggle("compact", with_keys.every((b) => b.dataset.fit === "key"));
    return true;
  }
}
