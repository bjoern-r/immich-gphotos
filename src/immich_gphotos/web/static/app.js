/* Shared browser utilities. Page-specific logic stays inline in its template;
   only things more than one page needs live here. */
(function () {
  "use strict";

  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");

  /* Tween a counter to a new value. No-ops when the value did not change --
     the dashboard receives a status frame every 2s and re-animating an
     unchanged number is noise, not feedback. */
  function countUp(el, value) {
    const target = Number(value) || 0;
    const from = Number(el.dataset.value);
    if (Number.isFinite(from) && from === target) return;
    el.dataset.value = String(target);

    if (!Number.isFinite(from) || reduced.matches) {
      el.textContent = String(target);
      return;
    }

    el.classList.remove("is-changed");
    void el.offsetWidth; /* restart the flash animation */
    el.classList.add("is-changed");

    const start = performance.now();
    const duration = 420;
    function frame(now) {
      const t = Math.min(1, (now - start) / duration);
      const eased = 1 - Math.pow(1 - t, 3);
      el.textContent = String(Math.round(from + (target - from) * eased));
      if (t < 1) requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  }

  function toastRegion() {
    let region = document.getElementById("toasts");
    if (!region) {
      region = document.createElement("div");
      region.id = "toasts";
      region.className = "toasts";
      region.setAttribute("role", "status");
      region.setAttribute("aria-live", "polite");
      document.body.appendChild(region);
    }
    return region;
  }

  function toast(message, options) {
    const tone = (options && options.tone) || "ok";
    const el = document.createElement("div");
    el.className = "toast toast--" + tone;
    el.textContent = message; /* never innerHTML: messages carry server text */
    toastRegion().appendChild(el);
    setTimeout(() => {
      el.classList.add("is-leaving");
      el.addEventListener("transitionend", () => el.remove(), { once: true });
    }, 4200);
  }

  /* Replaces window.prompt for the one control that can destroy data. The
     server contract is unchanged: it still demands the exact phrase. */
  function confirmPhrase(options) {
    return new Promise((resolve) => {
      const dialog = document.createElement("dialog");
      dialog.className = "dialog";
      dialog.setAttribute("aria-labelledby", "confirm-phrase-title");
      dialog.innerHTML =
        '<form method="dialog" class="dialog__body">' +
        '<h2 class="dialog__title" id="confirm-phrase-title"></h2>' +
        '<p class="dialog__text"></p>' +
        '<label class="field"><span class="field__label"></span>' +
        '<input class="input" type="text" autocomplete="off" spellcheck="false"></label>' +
        '<div class="dialog__actions">' +
        '<button value="cancel" class="btn btn--ghost" type="submit">Cancel</button>' +
        '<button value="confirm" class="btn btn--danger" type="submit" disabled>Enable deletions</button>' +
        "</div></form>";

      /* Static markup above; all caller-supplied text is set via textContent. */
      dialog.querySelector(".dialog__title").textContent = options.title;
      dialog.querySelector(".dialog__text").textContent = options.body;
      dialog.querySelector(".field__label").textContent =
        'Type "' + options.phrase + '" to confirm';

      const input = dialog.querySelector(".input");
      const confirm = dialog.querySelector('button[value="confirm"]');
      input.addEventListener("input", () => {
        confirm.disabled = input.value !== options.phrase;
      });

      /* <form method="dialog"> resolves implicit Enter submission to the
         first submit button in tree order, which is Cancel -- Confirm being
         disabled does not stop that. Cancel stays visually first (the
         correct order); Enter is handled here instead so it activates
         Confirm when the phrase matches, and does nothing otherwise. */
      input.addEventListener("keydown", (event) => {
        if (event.key !== "Enter") return;
        event.preventDefault();
        if (!confirm.disabled) confirm.click();
      });

      dialog.addEventListener("close", () => {
        const ok = dialog.returnValue === "confirm" && input.value === options.phrase;
        dialog.remove();
        resolve(ok);
      });

      document.body.appendChild(dialog);
      dialog.showModal();
      input.focus();
    });
  }

  function copyButton(button, text) {
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(text);
        button.classList.add("is-copied");
        const original = button.getAttribute("aria-label") || "Copy";
        button.setAttribute("aria-label", "Copied");
        setTimeout(() => {
          button.classList.remove("is-copied");
          button.setAttribute("aria-label", original);
        }, 1600);
      } catch (err) {
        toast("Could not copy to the clipboard. Select the text and copy it manually.", {
          tone: "warn",
        });
      }
    });
  }

  /* `onError`, when given, is called on every EventSource error -- including
     transient ones the browser will retry on its own. The caller decides
     whether `source.readyState` (passed through) means "still reconnecting"
     or "dead": a session-token rotation 307s /events to /login, EventSource
     gets text/html back instead of text/event-stream, and per spec that
     closes the stream for good with no further retries -- readyState then
     reads EventSource.CLOSED. */
  function subscribeStatus(handler, onError) {
    const source = new EventSource("/events");
    source.onmessage = (event) => {
      let data;
      try {
        data = JSON.parse(event.data);
      } catch (err) {
        return;
      }
      handler(data);
    };
    if (onError) {
      source.onerror = () => onError(source.readyState);
    }
    return source;
  }


  /* ---- Upload selection (the shared _selection.html partial) ---------------
     Settings and the setup wizard both mount this on the same markup, so the
     two pickers cannot drift. `mount(root)` returns:
       load(filters, status)  fill the pickers; `filters` is the saved selection
       value()                -> {album_allowlist, tag_allowlist, excluded_tags}
       validate()             -> an error message, or null
     Ids the user selected that Immich no longer returns stay visible, marked
     "missing in Immich", so they can be unticked rather than dropped silently.
     Text is only ever set via textContent: names come from Immich. */
  function mountSelection(root) {
    const $ = (role) => root.querySelector('[data-role="' + role + '"]');
    const picked = { album: new Set(), tag: new Set(), exclude: new Set() };
    const catalog = { album: null, tag: null }; // null = not loaded / unavailable
    const disabled = { album: false, tag: false };
    const notes = { album: "", tag: "" };
    const search = { album: "", tag: "", exclude: "" };
    const modeInputs = root.querySelectorAll('input[name="selection_mode"]');

    function mode() {
      for (const input of modeInputs) if (input.checked) return input.value;
      return "all";
    }

    function itemsFor(kind) {
      if (kind === "album") {
        return (catalog.album || []).map((a) => ({
          id: a.id, label: a.name, meta: a.asset_count + " assets",
        }));
      }
      return (catalog.tag || []).map((t) => ({ id: t.id, label: t.value, meta: "" }));
    }

    function render(kind) {
      const listKey = kind === "album" ? "album" : kind === "tag" ? "tag" : "exclude";
      const source = kind === "album" ? "album" : "tag";
      const list = $(listKey + "-list");
      const set = picked[listKey];
      const items = itemsFor(source);
      const known = new Set(items.map((i) => i.id));
      const term = search[listKey].trim().toLowerCase();
      const off = disabled[source];
      list.setAttribute("aria-disabled", off ? "true" : "false");
      list.textContent = "";

      const rows = items.filter((i) => !term || i.label.toLowerCase().includes(term));
      // A selected id Immich no longer returns is still shown (only once the
      // catalogue actually loaded, otherwise every id would look missing).
      const loaded = catalog[source] !== null;
      const ghosts = [...set].filter((id) => !known.has(id)).map((id) => ({
        id, label: id, meta: loaded ? "missing in Immich" : "", missing: loaded,
      }));
      rows.concat(ghosts).forEach((item) => {
        const label = document.createElement("label");
        label.className = "checklist__item";
        const box = document.createElement("input");
        box.type = "checkbox";
        box.checked = set.has(item.id);
        box.disabled = off && !set.has(item.id);
        box.addEventListener("change", () => {
          if (box.checked) set.add(item.id); else set.delete(item.id);
          updateWorkflowStatus();
        });
        const name = document.createElement("span");
        name.textContent = item.label;
        label.appendChild(box);
        label.appendChild(name);
        if (item.meta) {
          const meta = document.createElement("span");
          meta.className = "checklist__meta" + (item.missing ? " checklist__missing" : "");
          meta.textContent = item.meta;
          label.appendChild(meta);
        }
        list.appendChild(label);
      });
      if (!list.children.length) {
        const empty = document.createElement("p");
        empty.className = "checklist__empty field__hint";
        empty.textContent = off ? "Unavailable." : loaded ? "Nothing matches." : "Loading…";
        list.appendChild(empty);
      }
    }

    function renderAll() {
      $("includes").hidden = mode() !== "selected";
      render("album");
      render("tag");
      render("exclude");
      $("album-note").textContent = notes.album;
      $("tag-note").textContent = notes.tag;
      const excludeNote = $("exclude-note");
      excludeNote.textContent = notes.tag || "Exclusions win over everything above, including child tags.";
    }

    let status = {};
    function updateWorkflowStatus() {
      const el = $("workflow-status");
      if (!status || !status.workflow_registered) {
        el.textContent = "";
        return;
      }
      el.textContent = status.workflow_filtered
        ? "Immich-side filtering is active: the workflow only notifies this service about matching tags. " +
          "This service still checks every asset itself."
        : "Filtering happens only in immich-gphotos. The Immich workflow notifies it about every new " +
          "asset (an album selection, or no tag rule, cannot be expressed as an Immich workflow filter).";
    }

    async function fetchCatalog(kind) {
      const path = kind === "album" ? "/api/immich/albums" : "/api/immich/tags";
      try {
        const response = await fetch(path);
        const data = await response.json().catch(() => ({}));
        if (response.ok) {
          catalog[kind] = data;
          disabled[kind] = false;
          notes[kind] = kind === "tag" ? "Child tags are included automatically." : "";
          return;
        }
        catalog[kind] = null;
        if (data && data.missing_permission) {
          disabled[kind] = true;
          notes[kind] =
            "Tag rules are unavailable: the Immich API key is missing the " +
            data.missing_permission + " permission. Add it in Immich and reload this page.";
        } else {
          notes[kind] = (data && data.detail) || "Could not load the list from Immich.";
        }
      } catch (err) {
        catalog[kind] = null;
        notes[kind] = "Could not reach this service to load the list.";
      }
    }

    modeInputs.forEach((input) => input.addEventListener("change", renderAll));
    ["album", "tag", "exclude"].forEach((key) => {
      $(key + "-search").addEventListener("input", (event) => {
        search[key] = event.target.value;
        render(key);
      });
    });

    async function load(filters, newStatus) {
      filters = filters || {};
      status = newStatus || {};
      picked.album = new Set(filters.album_allowlist || []);
      picked.tag = new Set(filters.tag_allowlist || []);
      picked.exclude = new Set(filters.excluded_tags || []);
      const selected = picked.album.size > 0 || picked.tag.size > 0;
      modeInputs.forEach((input) => { input.checked = input.value === (selected ? "selected" : "all"); });
      renderAll();
      updateWorkflowStatus();
      // Pickers fill in after the rest of the page: a slow Immich must not
      // hold the form hostage.
      await Promise.all([fetchCatalog("album"), fetchCatalog("tag")]);
      renderAll();
    }

    function value() {
      const selected = mode() === "selected";
      return {
        album_allowlist: selected ? [...picked.album] : [],
        tag_allowlist: selected ? [...picked.tag] : [],
        excluded_tags: [...picked.exclude],
      };
    }

    function validate() {
      const error = $("selection-error");
      const v = value();
      const bad = mode() === "selected" && !v.album_allowlist.length && !v.tag_allowlist.length;
      error.hidden = !bad;
      error.textContent = bad
        ? "Pick at least one album or tag, or choose Upload everything."
        : "";
      return bad ? error.textContent : null;
    }

    return { load, value, validate };
  }

  window.igp = {
    countUp, toast, confirmPhrase, copyButton, subscribeStatus,
    selection: { mount: mountSelection },
  };
})();
