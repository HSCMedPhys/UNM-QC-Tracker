// Phantom builder: place ROIs on the reference image and define measurements. No inline script (CSP).
(function () {
  "use strict";
  var root = document.getElementById("pb");
  if (!root) return;
  var data = JSON.parse(root.getAttribute("data-design") || "{}");
  var editable = root.getAttribute("data-edit") === "1";
  var rois = data.rois || [], measures = data.measures || [], ref = data.ref || {}, types = data.types || {};
  var tools = data.tools || [], toolTypes = data.tool_types || {}, placing = null, tdrag = null;
  var sp = ref.spacing || [1, 1], ctr = ref.centre || [0, 0];
  var pxmm = (sp[0] + sp[1]) / 2;
  var svg = document.getElementById("pb-svg");
  var NS = "http://www.w3.org/2000/svg";
  var selected = null, drag = null;
  var LIMITS = [["fail_low", "Fail below"], ["warn_low", "Warn below"], ["warn_high", "Warn above"], ["fail_high", "Fail above"],
                ["nominal", "Nominal"], ["warn", "± warn"], ["fail", "± fail"]];

  function el(tag, attrs, text) {
    var e = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === "checked" || k === "disabled" || k === "selected") { if (attrs[k]) e[k] = true; }
      else e.setAttribute(k, attrs[k]);
    });
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function num(v, d) { var f = parseFloat(v); return isFinite(f) ? f : d; }
  function r1(v) { return Math.round(v * 10) / 10; }
  function toPx(x, y) { return [ctr[1] + x / sp[1], ctr[0] + y / sp[0]]; }      // [col,row]
  function toMm(col, row) { return [r1((col - ctr[1]) * sp[1]), r1((row - ctr[0]) * sp[0])]; }
  function nextKey(base) {
    var i = 1, keys = rois.map(function (r) { return r.key; });
    while (keys.indexOf(base + i) >= 0) i++;
    return base + i;
  }

  // ------------------------------------------------------------------ drawing
  function draw() {
    if (!svg) return;
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    var c = toPx(0, 0), s = Math.max(ref.cols || 256, ref.rows || 256) / 120;
    var cross = document.createElementNS(NS, "path");
    cross.setAttribute("d", "M" + (c[0] - 4 * s) + " " + c[1] + "h" + 8 * s + "M" + c[0] + " " + (c[1] - 4 * s) + "v" + 8 * s);
    cross.setAttribute("class", "pb-centre");
    svg.appendChild(cross);
    rois.forEach(function (r, i) {
      var p = toPx(num(r.x, 0), num(r.y, 0)), shape;
      if (r.shape === "rect") {
        var w = num(r.w, 10) / sp[1], h = num(r.h, 10) / sp[0];
        shape = document.createElementNS(NS, "rect");
        shape.setAttribute("x", p[0] - w / 2); shape.setAttribute("y", p[1] - h / 2);
        shape.setAttribute("width", w); shape.setAttribute("height", h);
      } else {
        shape = document.createElementNS(NS, "circle");
        shape.setAttribute("cx", p[0]); shape.setAttribute("cy", p[1]); shape.setAttribute("r", num(r.r, 5) / pxmm);
      }
      shape.setAttribute("class", "pb-roi" + (r.refine ? " refine" : "") + (selected === i ? " sel" : ""));
      shape.setAttribute("data-i", i);
      svg.appendChild(shape);
      if (r.refine && num(r.search, 3) > 0 && r.shape !== "rect") {
        var halo = document.createElementNS(NS, "circle");
        halo.setAttribute("cx", p[0]); halo.setAttribute("cy", p[1]);
        halo.setAttribute("r", (num(r.r, 5) + num(r.search, 3)) / pxmm);
        halo.setAttribute("class", "pb-halo");
        svg.appendChild(halo);
      }
      var t = document.createElementNS(NS, "text");
      t.setAttribute("x", p[0]); t.setAttribute("y", p[1] - (r.shape === "rect" ? num(r.h, 10) / sp[0] / 2 : num(r.r, 5) / pxmm) - 2 * s);
      t.setAttribute("class", "pb-label"); t.setAttribute("font-size", 3.6 * s);
      t.textContent = r.label || r.key;
      svg.appendChild(t);
    });
    drawTools(s);
  }

  // ------------------------------------------------------------------ tools on the image
  function svgEl(tag, attrs) {
    var e = document.createElementNS(NS, tag);
    Object.keys(attrs).forEach(function (k) { e.setAttribute(k, attrs[k]); });
    svg.appendChild(e); return e;
  }
  function handle(x, y, tp, cls, s) {
    var p = toPx(num(x, 0), num(y, 0));
    return svgEl("circle", { cx: p[0], cy: p[1], r: 2.2 * s, "class": "pb-handle " + (cls || ""), "data-tp": tp });
  }
  function box(x, y, w, h, tp, cls) {
    var p = toPx(num(x, 0), num(y, 0)), W = num(w, 10) / sp[1], H = num(h, 10) / sp[0];
    return svgEl("rect", { x: p[0] - W / 2, y: p[1] - H / 2, width: W, height: H, "class": "pb-tool " + (cls || ""), "data-tp": tp });
  }
  function tlabel(x, y, text, s) {
    var p = toPx(num(x, 0), num(y, 0));
    var t = svgEl("text", { x: p[0], y: p[1], "class": "pb-label pb-tlabel", "font-size": 3.2 * s });
    t.textContent = text;
  }
  function drawTools(s) {
    tools.forEach(function (t, ti) {
      var on = placing === ti ? " on" : "";
      if (t.type === "profile") {
        [["x1", "y1", "x2", "y2", "a"], ["x3", "y3", "x4", "y4", "b"]].forEach(function (k) {
          if (t[k[0]] === undefined || t[k[0]] === "" || t[k[0]] === null) return;
          var a = toPx(num(t[k[0]], 0), num(t[k[1]], 0));
          if (t[k[2]] !== undefined && t[k[2]] !== "" && t[k[2]] !== null) {
            var b = toPx(num(t[k[2]], 0), num(t[k[3]], 0));
            svgEl("line", { x1: a[0], y1: a[1], x2: b[0], y2: b[1], "class": "pb-tline" + on, "stroke-width": Math.max(2, num(t.width, 2) / pxmm) });
            handle(t[k[2]], t[k[3]], ti + ":" + k[2] + ":" + k[3], on, s);
          }
          handle(t[k[0]], t[k[1]], ti + ":" + k[0] + ":" + k[1], on, s);
        });
        if (t.x1 !== undefined) tlabel(t.x1, num(t.y1, 0) - 3, t.label || t.key, s);
      } else if (t.type === "mtf" && t.x !== undefined) {
        box(t.x, t.y, t.w || 12, t.h || 20, ti + ":x:y", on);
        tlabel(t.x, num(t.y, 0) - num(t.h || 20, 20) / 2 - 1.5, t.label || t.key, s);
      } else if (t.type === "bars") {
        (t.groups || []).forEach(function (g, gi) {
          box(g.x, g.y, g.w || 8, g.h || 8, ti + ":groups." + gi, on);
          tlabel(g.x, num(g.y, 0) - num(g.h || 8, 8) / 2 - 1, g.value !== undefined && g.value !== "" ? String(g.value) : "G" + (gi + 1), s);
        });
      } else if (t.type === "lcd") {
        (t.objects || []).forEach(function (o, oi) {
          var p = toPx(num(o.x, 0), num(o.y, 0));
          svgEl("circle", { cx: p[0], cy: p[1], r: num(o.r, 3) / pxmm, "class": "pb-tool" + on, "data-tp": ti + ":objects." + oi });
          tlabel(o.x, num(o.y, 0) - num(o.r, 3) - 1, String(oi + 1), s);
        });
      } else if (t.type === "geometry") {
        (t.points || []).forEach(function (q, qi) {
          handle(q.x, q.y, ti + ":points." + qi, "pt" + on, s);
          tlabel(q.x, num(q.y, 0) - 3, q.key, s);
        });
      }
    });
  }
  function partOf(tp) {
    var bits = tp.split(":"), t = tools[+bits[0]];
    if (bits[1].indexOf(".") > 0) { var pp = bits[1].split("."); return { obj: t[pp[0]][+pp[1]], fx: "x", fy: "y" }; }
    return { obj: t, fx: bits[1], fy: bits[2] };
  }
  function placeTool(mm) {
    var t = tools[placing];
    if (!t) return;
    if (t.type === "profile") {
      var order = [["x1", "y1"], ["x2", "y2"], ["x3", "y3"], ["x4", "y4"]], maxn = t.crossed ? 4 : 2, k;
      for (k = 0; k < maxn; k++) { if (t[order[k][0]] === undefined || t[order[k][0]] === "" || t[order[k][0]] === null) break; }
      if (k >= maxn) { order.forEach(function (o) { delete t[o[0]]; delete t[o[1]]; }); k = 0; }
      t[order[k][0]] = mm[0]; t[order[k][1]] = mm[1];
    } else if (t.type === "mtf") { t.x = mm[0]; t.y = mm[1]; t.w = t.w || 12; t.h = t.h || 20; }
    else if (t.type === "bars") { t.groups = t.groups || []; t.groups.push({ x: mm[0], y: mm[1], w: 8, h: 8, value: "", orient: "x" }); }
    else if (t.type === "lcd") { t.objects = t.objects || []; t.objects.push({ x: mm[0], y: mm[1], r: 3 }); }
    else if (t.type === "geometry") {
      t.points = t.points || [];
      var n = t.points.length, key = String.fromCharCode(97 + (n % 26)) + (n >= 26 ? Math.floor(n / 26) : "");
      t.points.push({ key: key, x: mm[0], y: mm[1], search: 4 });
    }
  }

  function svgPoint(ev) {
    var pt = svg.createSVGPoint();
    pt.x = ev.clientX; pt.y = ev.clientY;
    return pt.matrixTransform(svg.getScreenCTM().inverse());
  }

  if (svg && editable) {
    svg.addEventListener("mousedown", function (ev) {
      var tp = ev.target.getAttribute("data-tp");
      if (tp) {
        var pt = partOf(tp), p0 = svgPoint(ev), c0 = toPx(num(pt.obj[pt.fx], 0), num(pt.obj[pt.fy], 0));
        tdrag = { part: pt, dx: p0.x - c0[0], dy: p0.y - c0[1] }; ev.preventDefault(); return;
      }
      var i = ev.target.getAttribute("data-i");
      if (i !== null) {
        selected = +i;
        var p = svgPoint(ev), r = rois[selected], c = toPx(num(r.x, 0), num(r.y, 0));
        drag = { dx: p.x - c[0], dy: p.y - c[1], moved: false };
        draw(); renderRois(); ev.preventDefault();
      }
    });
    svg.addEventListener("mousemove", function (ev) {
      if (tdrag) {
        var q = svgPoint(ev), m2 = toMm(q.x - tdrag.dx, q.y - tdrag.dy);
        tdrag.part.obj[tdrag.part.fx] = m2[0]; tdrag.part.obj[tdrag.part.fy] = m2[1]; tdrag.moved = true; draw(); return;
      }
      if (!drag || selected === null) return;
      var p = svgPoint(ev), mm = toMm(p.x - drag.dx, p.y - drag.dy);
      rois[selected].x = mm[0]; rois[selected].y = mm[1]; drag.moved = true;
      draw();
    });
    window.addEventListener("mouseup", function () {
      if (drag) { drag = null; renderRois(); }
      if (tdrag) { var moved = tdrag.moved; tdrag = null; if (moved) { svg.dataset.skipClick = "1"; renderTools(); } }
    });
    svg.addEventListener("click", function (ev) {
      if (ev.target.getAttribute("data-i") !== null) return;
      if (svg.dataset.skipClick) { delete svg.dataset.skipClick; return; }
      if (ev.target.getAttribute("data-tp") !== null && placing === null) return;
      var p = svgPoint(ev), mm = toMm(p.x, p.y);
      if (placing !== null) { placeTool(mm); draw(); renderTools(); renderMeasures(); return; }
      var shape = (document.querySelector("input[name=pb_shape]:checked") || {}).value || "circle";
      var r = { key: nextKey(shape === "rect" ? "region" : "insert"), shape: shape, x: mm[0], y: mm[1],
                refine: shape === "circle" && document.getElementById("pb-refine").checked, search: 3 };
      r.label = r.key;
      if (shape === "rect") { r.w = num(document.getElementById("pb-w").value, 10); r.h = num(document.getElementById("pb-h").value, 10); }
      else r.r = num(document.getElementById("pb-r").value, 5);
      rois.push(r); selected = rois.length - 1;
      draw(); renderRois(); renderMeasures();
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && placing !== null) { placing = null; draw(); renderTools(); return; }
      if (selected === null || /INPUT|SELECT|TEXTAREA/.test((ev.target || {}).tagName || "")) return;
      var step = ev.shiftKey ? 1 : 0.2, r = rois[selected], k = ev.key;
      if (k === "ArrowLeft") r.x = r1(num(r.x, 0) - step); else if (k === "ArrowRight") r.x = r1(num(r.x, 0) + step);
      else if (k === "ArrowUp") r.y = r1(num(r.y, 0) - step); else if (k === "ArrowDown") r.y = r1(num(r.y, 0) + step);
      else if (k === "Delete" || k === "Backspace") { rois.splice(selected, 1); selected = null; }
      else return;
      ev.preventDefault(); draw(); renderRois(); renderMeasures();
    });
  }
  var contrast = document.getElementById("pb-contrast"), img = document.getElementById("pb-img");
  if (contrast && img) contrast.addEventListener("input", function () {
    img.style.filter = "contrast(" + contrast.value + "%) brightness(" + (100 + (contrast.value - 100) / 4) + "%)";
  });

  // ------------------------------------------------------------------ ROI table
  function input(obj, field, w, type) {
    var e = el("input", { type: type || "text", value: obj[field] === undefined || obj[field] === null ? "" : obj[field], style: "width:" + w + "px" });
    if (!editable) e.disabled = true;
    e.addEventListener("change", function () {
      obj[field] = type === "number" || ["x", "y", "r", "w", "h", "search"].indexOf(field) >= 0 ? num(e.value, undefined) : e.value.trim();
      draw(); if (field === "key" || field === "label") { renderMeasures(); }
    });
    return e;
  }
  function renderRois() {
    var tb = document.getElementById("pb-rois");
    if (!tb) return;
    while (tb.firstChild) tb.removeChild(tb.firstChild);
    if (!rois.length) {
      var tr0 = el("tr"); tr0.appendChild(el("td", { colspan: 8, class: "muted" }, "No ROIs yet. Click the image to add one."));
      tb.appendChild(tr0);
    }
    rois.forEach(function (r, i) {
      var tr = el("tr", { class: selected === i ? "pb-sel" : "" });
      tr.addEventListener("click", function () { if (selected !== i) { selected = i; draw(); renderRois(); } });
      tr.appendChild(el("td")).appendChild(input(r, "label", 110));
      tr.appendChild(el("td")).appendChild(input(r, "key", 80));
      var sh = el("select"); if (!editable) sh.disabled = true;
      [["circle", "Circle"], ["rect", "Rectangle"]].forEach(function (o) { sh.appendChild(el("option", { value: o[0], selected: r.shape === o[0] }, o[1])); });
      sh.addEventListener("change", function () { r.shape = sh.value; if (sh.value === "rect") { r.w = r.w || 10; r.h = r.h || 10; } else { r.r = r.r || 5; } draw(); renderRois(); });
      tr.appendChild(el("td")).appendChild(sh);
      tr.appendChild(el("td")).appendChild(input(r, "x", 56));
      tr.appendChild(el("td")).appendChild(input(r, "y", 56));
      var sz = el("td");
      if (r.shape === "rect") { sz.appendChild(input(r, "w", 46)); sz.appendChild(document.createTextNode(" × ")); sz.appendChild(input(r, "h", 46)); }
      else sz.appendChild(input(r, "r", 50));
      tr.appendChild(sz);
      var rf = el("td"), cb = el("input", { type: "checkbox", checked: !!r.refine, title: "Re-centre on the insert" });
      if (!editable) cb.disabled = true;
      cb.addEventListener("change", function () { r.refine = cb.checked; draw(); });
      rf.appendChild(cb); rf.appendChild(document.createTextNode(" ")); rf.appendChild(input(r, "search", 38));
      tr.appendChild(rf);
      var del = el("td");
      if (editable) {
        var b = el("button", { type: "button", class: "btn small danger", title: "Remove ROI" }, "✕");
        b.addEventListener("click", function (ev) { ev.stopPropagation(); rois.splice(i, 1); selected = null; draw(); renderRois(); renderMeasures(); });
        del.appendChild(b);
      }
      tr.appendChild(del);
      tb.appendChild(tr);
    });
  }

  // ------------------------------------------------------------------ tools panel
  var HELP = {
    profile: "Draw a line across the ramp, wedge or wire (2 clicks; 4 for a crossed pair). FWHM x factor: 0.1 for a 10:1 ramp, tan(angle) for a wire or wedge. A crossed pair gives 2ab/(a+b), which cancels phantom tilt.",
    mtf: "Click to place a box over a straight edge tilted 2-8 deg (slanted-edge method), or over a wire or bead. Gives MTF50 and MTF10 in lp/mm.",
    bars: "Click once per bar or hole group, finest last or first. Give each group its value (lp/mm, or hole size in mm with 'finer = lower'). Modulation is relative to the coarsest group, or to the contrast of two reference ROIs if chosen. Groups are counted coarse to fine until the first one below the threshold.",
    lcd: "Click on each low-contrast object, in the order you score them. Background is a ring around each object. Rose: CNR x sqrt(pixels in object), seen if 4-5 or more. CNR: seen if CNR passes the threshold. Correlated noise (CT kernels) makes Rose optimistic, so set the threshold against your own visual scoring.",
    geometry: "Click on pins or markers; each is found automatically within its search margin. List distances as a-b and angles as a-b-c (angle at b). Diameters are edge-to-edge through the phantom centre at the angles listed (0 = left-right). Pins also correct phantom rotation."
  };
  function outputsFor(t) {
    if (t.type === "profile") return ["fwhm", "fwtm", "centre", "peak"].concat(t.x3 !== undefined && t.x3 !== "" && t.x3 !== null ? ["fwhm_a", "fwhm_b", "centre_diff", "length_diff"] : []);
    if (t.type === "mtf") return ["mtf50", "mtf10", "nyquist"].concat(t.at !== undefined && t.at !== "" && t.at !== null ? ["mtf_at"] : []);
    if (t.type === "bars") return ["resolved", "groups_resolved"].concat((t.groups || []).map(function (g, i) { return "g" + (i + 1); }));
    if (t.type === "lcd") return ["seen"].concat((t.objects || []).map(function (o, i) { return "o" + (i + 1); }));
    if (t.type === "geometry") {
      return asList(t.distances).map(function (d) { return d.split("-").slice(0, 2).join("_"); })
        .concat(asList(t.angles).map(function (a) { return "ang_" + a.split("-").join("_"); }))
        .concat(asList(t.diameters).map(function (a) { return "d" + (((Math.round(parseFloat(a)) % 180) + 180) % 180); }));
    }
    return [];
  }
  function asList(v) {
    if (Array.isArray(v)) return v.map(String).filter(function (x) { return x.trim(); });
    return String(v || "").split(",").map(function (x) { return x.trim(); }).filter(Boolean);
  }
  function field(row, label, node) { var l = el("label"); l.appendChild(el("span", {}, label)); l.appendChild(node); row.appendChild(l); return node; }
  function choice(obj, f, opts, after) {
    var s = el("select"); if (!editable) s.disabled = true;
    opts.forEach(function (o) { s.appendChild(el("option", { value: o[0], selected: String(obj[f] || opts[0][0]) === o[0] }, o[1])); });
    s.addEventListener("change", function () { obj[f] = s.value; if (after) after(); });
    return s;
  }
  function numIn(obj, f, w) {
    var e = el("input", { type: "text", value: obj[f] === undefined || obj[f] === null ? "" : obj[f], style: "width:" + (w || 50) + "px" });
    if (!editable) e.disabled = true;
    e.addEventListener("change", function () { var v = e.value.trim(); obj[f] = v === "" ? "" : num(v, v); draw(); renderMeasures(); });
    return e;
  }
  function listIn(obj, f, w, ph) {
    var e = el("input", { type: "text", value: asList(obj[f]).join(", "), style: "width:" + (w || 140) + "px", placeholder: ph || "" });
    if (!editable) e.disabled = true;
    e.addEventListener("change", function () { obj[f] = asList(e.value); renderMeasures(); });
    return e;
  }
  function partTable(t, part, cols) {
    var tbl = el("table", { class: "pb-table pb-parts" }), head = el("tr");
    cols.concat([["", ""]]).forEach(function (c) { head.appendChild(el("th", {}, c[1])); });
    tbl.appendChild(head);
    (t[part] || []).forEach(function (o, i) {
      var tr = el("tr");
      cols.forEach(function (c) {
        var td = el("td");
        if (c[2] === "orient") td.appendChild(choice(o, "orient", [["x", "along x (vertical bars)"], ["y", "along y (horizontal bars)"]], draw));
        else if (c[2] === "check") { var cb = el("input", { type: "checkbox", checked: !!o[c[0]] }); if (!editable) cb.disabled = true; cb.addEventListener("change", function () { o[c[0]] = cb.checked; }); td.appendChild(cb); }
        else if (c[2] === "text") { var ti = el("input", { type: "text", value: o[c[0]] || "", style: "width:46px" }); if (!editable) ti.disabled = true; ti.addEventListener("change", function () { o[c[0]] = ti.value.trim().toLowerCase(); draw(); renderMeasures(); }); td.appendChild(ti); }
        else td.appendChild(numIn(o, c[0], 46));
        tr.appendChild(td);
      });
      var td = el("td");
      if (editable) { var b = el("button", { type: "button", class: "btn small danger" }, "✕"); b.addEventListener("click", function () { t[part].splice(i, 1); draw(); renderTools(); renderMeasures(); }); td.appendChild(b); }
      tr.appendChild(td); tbl.appendChild(tr);
    });
    if (!(t[part] || []).length) { var tr0 = el("tr"); tr0.appendChild(el("td", { colspan: cols.length + 1, class: "muted" }, "None yet: press “Place on image” and click.")); tbl.appendChild(tr0); }
    return tbl;
  }
  function roiChoice(obj, f) {
    var s = el("select"); if (!editable) s.disabled = true;
    s.appendChild(el("option", { value: "" }, "—"));
    rois.forEach(function (r) { s.appendChild(el("option", { value: r.key, selected: obj[f] === r.key }, r.label || r.key)); });
    s.addEventListener("change", function () { obj[f] = s.value; });
    return s;
  }
  function renderTools() {
    var boxEl = document.getElementById("pb-tools");
    if (!boxEl) return;
    while (boxEl.firstChild) boxEl.removeChild(boxEl.firstChild);
    var status = document.getElementById("pb-placing");
    if (status) status.textContent = placing !== null && tools[placing] ? "Placing “" + (tools[placing].label || tools[placing].key) + "”: click the image. Esc or “Done” to stop." : "";
    if (!tools.length) boxEl.appendChild(el("p", { class: "muted" }, "No tools yet."));
    tools.forEach(function (t, ti) {
      if (t.type === "profile" && t.crossed === undefined) t.crossed = t.x3 !== undefined && t.x3 !== "" && t.x3 !== null;
      var card = el("div", { class: "pb-m" + (placing === ti ? " pb-on" : "") }), row = el("div", { class: "pb-row" });
      field(row, "Label", input(t, "label", 170));
      field(row, "Key", input(t, "key", 90));
      row.appendChild(el("span", { class: "pill info", style: "align-self:center" }, toolTypes[t.type] || t.type));
      if (editable) {
        var pl = el("button", { type: "button", class: "btn small" + (placing === ti ? " primary" : "") }, placing === ti ? "Done" : "Place on image");
        pl.addEventListener("click", function () { placing = placing === ti ? null : ti; draw(); renderTools(); if (placing !== null) showStage(); });
        row.appendChild(pl);
        var del = el("button", { type: "button", class: "btn small danger" }, "Remove");
        del.addEventListener("click", function () { tools.splice(ti, 1); placing = null; draw(); renderTools(); renderMeasures(); });
        row.appendChild(del);
      }
      card.appendChild(row);
      var r2 = el("div", { class: "pb-row lim" });
      if (t.type === "profile") {
        field(r2, "Strip width mm", numIn(t, "width", 46)); field(r2, "Factor", numIn(t, "factor", 46));
        field(r2, "Peak is", choice(t, "polarity", [["", "auto"], ["bright", "bright"], ["dark", "dark"]]));
        var cr = el("input", { type: "checkbox", checked: !!t.crossed }); if (!editable) cr.disabled = true;
        cr.addEventListener("change", function () { t.crossed = cr.checked; if (!cr.checked) { ["x3", "y3", "x4", "y4"].forEach(function (k) { delete t[k]; }); } draw(); renderTools(); renderMeasures(); });
        field(r2, "Crossed pair", cr);
        ["x1", "y1", "x2", "y2"].concat(t.crossed ? ["x3", "y3", "x4", "y4"] : []).forEach(function (k) { field(r2, k + " mm", numIn(t, k, 46)); });
      } else if (t.type === "mtf") {
        field(r2, "Object", choice(t, "mode", [["edge", "edge"], ["wire", "wire / bead"]]));
        ["x", "y", "w", "h"].forEach(function (k) { field(r2, k + " mm", numIn(t, k, 46)); });
        field(r2, "MTF at lp/mm", numIn(t, "at", 46));
      } else if (t.type === "bars") {
        field(r2, "Threshold", numIn(t, "threshold", 46));
        field(r2, "Finer group has", choice(t, "finer", [["higher", "higher value (lp/mm)"], ["lower", "lower value (mm)"]]));
        field(r2, "Contrast ref ROI A", roiChoice(t, "ref_a")); field(r2, "ROI B", roiChoice(t, "ref_b"));
      } else if (t.type === "lcd") {
        field(r2, "Score", choice(t, "method", [["rose", "Rose (CNR x sqrt N)"], ["cnr", "CNR"]]));
        field(r2, "Seen at or above", numIn(t, "threshold", 46));
        field(r2, "Count", choice(t, "count", [["consecutive", "in order, stop at first missed"], ["all", "all seen"]]));
      } else if (t.type === "geometry") {
        field(r2, "Distances", listIn(t, "distances", 150, "a-b, a-c"));
        field(r2, "Angles", listIn(t, "angles", 120, "b-a-c"));
        field(r2, "Diameters at deg", listIn(t, "diameters", 100, "0, 90"));
      }
      card.appendChild(r2);
      if (t.type === "bars") card.appendChild(partTable(t, "groups", [["x", "x mm"], ["y", "y mm"], ["w", "w mm"], ["h", "h mm"], ["value", "value"], ["orient", "profile", "orient"]]));
      if (t.type === "lcd") card.appendChild(partTable(t, "objects", [["x", "x mm"], ["y", "y mm"], ["r", "r mm"], ["refine", "re-centre", "check"], ["search", "search mm"]]));
      if (t.type === "geometry") card.appendChild(partTable(t, "points", [["key", "key", "text"], ["x", "x mm"], ["y", "y mm"], ["search", "search mm"]]));
      card.appendChild(el("p", { class: "muted", style: "font-size:12px;margin:6px 0 0" }, HELP[t.type] + "  Results: " + outputsFor(t).join(", ")));
      boxEl.appendChild(card);
    });
  }
  var addTool = document.getElementById("pb-add-tool");
  if (addTool) addTool.addEventListener("click", function () {
    var ty = document.getElementById("pb-tool-type").value, base = { profile: "profile", mtf: "mtf", bars: "bars", lcd: "lowcon", geometry: "geom" }[ty] || "tool", k = 1;
    var used = rois.map(function (r) { return r.key; }).concat(tools.map(function (t) { return t.key; }));
    while (used.indexOf(base + k) >= 0) k++;
    var t = { key: base + k, label: (toolTypes[ty] || ty).split(" (")[0] + " " + k, type: ty };
    if (ty === "profile") { t.width = 2; t.factor = 1; }
    if (ty === "mtf") { t.mode = "edge"; t.w = 12; t.h = 20; }
    if (ty === "bars") { t.threshold = 0.2; t.groups = []; }
    if (ty === "lcd") { t.method = "rose"; t.threshold = 5; t.objects = []; }
    if (ty === "geometry") { t.points = []; t.distances = []; t.angles = []; t.diameters = [0, 90]; }
    tools.push(t); placing = tools.length - 1; draw(); renderTools(); renderMeasures(); showStage();
  });
  function showStage() {
    var st = document.querySelector(".pb-stage");
    if (st && st.scrollIntoView) st.scrollIntoView({ block: "center" });
  }

  // ------------------------------------------------------------------ measurements
  function roiSelect(m, field) {
    var s = el("select"); if (!editable) s.disabled = true;
    s.appendChild(el("option", { value: "" }, "—"));
    rois.forEach(function (r) { s.appendChild(el("option", { value: r.key, selected: m[field] === r.key }, r.label || r.key)); });
    s.addEventListener("change", function () { m[field] = s.value; });
    return s;
  }
  function renderMeasures() {
    var box = document.getElementById("pb-measures");
    if (!box) return;
    while (box.firstChild) box.removeChild(box.firstChild);
    if (!measures.length) box.appendChild(el("p", { class: "muted" }, "No measurements yet. Use “Suggest measurements” or add one."));
    measures.forEach(function (m, i) {
      m.limits = m.limits || {};
      var card = el("div", { class: "pb-m" });
      var row = el("div", { class: "pb-row" });
      function lab(t, node) { var l = el("label"); l.appendChild(el("span", {}, t)); l.appendChild(node); row.appendChild(l); return node; }
      lab("Label", input(m, "label", 190));
      lab("Key", input(m, "key", 100));
      var ts = el("select"); if (!editable) ts.disabled = true;
      Object.keys(types).forEach(function (k) { ts.appendChild(el("option", { value: k, selected: m.type === k }, document.getElementById("pb-typenames").getAttribute("data-" + k) || k)); });
      ts.addEventListener("change", function () { m.type = ts.value; renderMeasures(); });
      lab("Measurement", ts);
      var n = types[m.type];
      if (n === 1 || n === 2) lab("ROI A", roiSelect(m, "a"));
      if (n === 2 || n === -2) lab(n === -2 ? "Compared with (B)" : "ROI B", roiSelect(m, "b"));
      if (m.type === "tool") {
        var tsel = el("select"); if (!editable) tsel.disabled = true;
        tsel.appendChild(el("option", { value: "" }, "—"));
        tools.forEach(function (t) { tsel.appendChild(el("option", { value: t.key, selected: m.tool === t.key }, t.label || t.key)); });
        tsel.addEventListener("change", function () { m.tool = tsel.value; m.output = ""; renderMeasures(); });
        lab("Tool", tsel);
        var tt = tools.filter(function (t) { return t.key === m.tool; })[0], osel = el("select"); if (!editable) osel.disabled = true;
        osel.appendChild(el("option", { value: "" }, "—"));
        (tt ? outputsFor(tt) : []).forEach(function (o) { osel.appendChild(el("option", { value: o, selected: m.output === o }, o)); });
        osel.addEventListener("change", function () { m.output = osel.value; });
        lab("Result", osel);
      }
      if (n < 0) {
        var g = el("input", { type: "text", value: (m.rois || []).join(", "), style: "width:170px", placeholder: "keys, comma separated" });
        if (!editable) g.disabled = true;
        g.addEventListener("change", function () { m.rois = g.value.split(",").map(function (x) { return x.trim(); }).filter(Boolean); });
        lab("ROIs", g);
      }
      lab("Units", input(m, "units", 56));
      if (editable) {
        var del = el("button", { type: "button", class: "btn small danger" }, "Remove");
        del.addEventListener("click", function () { measures.splice(i, 1); renderMeasures(); });
        row.appendChild(del);
      }
      card.appendChild(row);
      var lim = el("div", { class: "pb-row lim" });
      LIMITS.forEach(function (f) {
        var l = el("label"); l.appendChild(el("span", {}, f[1]));
        l.appendChild(input(m.limits, f[0], 64)); lim.appendChild(l);
      });
      card.appendChild(lim);
      box.appendChild(card);
    });
  }

  function addMeasure(m) {
    var sig = function (x) { return [x.type, x.a || "", x.b || "", (x.rois || []).join(","), x.tool || "", x.output || ""].join("|"); };
    if (measures.some(function (x) { return x.key === m.key || sig(x) === sig(m); })) return false;
    m.limits = m.limits || {}; measures.push(m); return true;
  }
  var addBtn = document.getElementById("pb-add-measure");
  if (addBtn) addBtn.addEventListener("click", function () {
    var k = 1; while (measures.some(function (m) { return m.key === "m" + k; })) k++;
    addMeasure({ key: "m" + k, label: "Measurement " + k, type: "mean", a: rois.length ? rois[0].key : "" });
    renderMeasures();
  });
  var sug = document.getElementById("pb-suggest");
  if (sug) sug.addEventListener("click", function () {
    var bg = rois.filter(function (r) { return /^(bg|background|centre|center|water)/.test(r.key) || /background/i.test(r.label || ""); })[0];
    if (!bg) bg = rois.filter(function (r) { return !r.refine && r.shape !== "rect"; }).sort(function (a, b) {
      return Math.hypot(a.x, a.y) - Math.hypot(b.x, b.y); })[0];
    var added = 0;
    if (bg) {
      if (addMeasure({ key: bg.key + "_mean", label: (bg.label || bg.key) + " mean", type: "mean", a: bg.key })) added++;
      if (addMeasure({ key: bg.key + "_noise", label: (bg.label || bg.key) + " noise (SD)", type: "sd", a: bg.key })) added++;
    }
    rois.forEach(function (r) {
      if (r === bg || !r.refine) return;
      if (addMeasure({ key: r.key + "_mean", label: (r.label || r.key) + " mean", type: "mean", a: r.key })) added++;
      if (bg && addMeasure({ key: r.key + "_cnr", label: (r.label || r.key) + " CNR", type: "cnr", a: r.key, b: bg.key })) added++;
    });
    var edge = rois.filter(function (r) { return r.shape === "rect" || /edge|unif|periph|top|bottom|left|right/i.test(r.key + " " + (r.label || "")); })
                   .filter(function (r) { return r !== bg; }).map(function (r) { return r.key; });
    if (edge.length >= 2 && bg) {
      var ct = document.querySelector("select[name=modality]") && document.querySelector("select[name=modality]").value === "CT";
      if (ct) { if (addMeasure({ key: "uniformity", label: "Uniformity (largest edge - centre)", type: "max_deviation", rois: edge, b: bg.key, units: "HU" })) added++; }
      else if (addMeasure({ key: "nonuniformity", label: "Non-uniformity", type: "nonuniformity", rois: edge.concat([bg.key]), units: "%" })) added++;
    }
    var UNITS = { fwhm: "mm", fwtm: "mm", centre: "mm", centre_diff: "mm", length_diff: "mm", fwhm_a: "mm", fwhm_b: "mm", mtf50: "lp/mm", mtf10: "lp/mm" };
    var NICE = { fwhm: "FWHM", mtf50: "MTF50", mtf10: "MTF10", resolved: "finest group resolved", seen: "objects seen" };
    tools.forEach(function (t) {
      var outs = outputsFor(t), pick = [];
      if (t.type === "profile") pick = outs.indexOf("fwhm_a") >= 0 ? ["fwhm", "centre_diff"] : ["fwhm"];
      else if (t.type === "mtf") pick = ["mtf50", "mtf10"];
      else if (t.type === "bars") pick = ["resolved"];
      else if (t.type === "lcd") pick = ["seen"];
      else pick = outs;
      pick.forEach(function (o) {
        if (addMeasure({ key: (t.key + "_" + o).slice(0, 40), label: (t.label || t.key) + " " + (NICE[o] || o.replace(/_/g, " ")), type: "tool", tool: t.key, output: o,
                         units: UNITS[o] || (t.type === "geometry" ? (o.indexOf("ang_") === 0 ? "deg" : "mm") : "") })) added++;
      });
    });
    var anchor = document.querySelector("select[name=anchor]");
    if (!anchor || anchor.value !== "image") { if (addMeasure({ key: "diameter", label: "Phantom diameter", type: "diameter", units: "mm" })) added++; }
    renderMeasures();
    var note = document.getElementById("pb-suggest-note");
    if (note) note.textContent = added ? added + " measurement(s) added. Check them and add limits." : "Nothing new to suggest.";
  });

  var form = document.getElementById("pb-form");
  if (form) form.addEventListener("submit", function () {
    document.getElementById("pb-rois-json").value = JSON.stringify(rois);
    document.getElementById("pb-measures-json").value = JSON.stringify(measures);
    document.getElementById("pb-tools-json").value = JSON.stringify(tools.map(function (t) { var c = Object.assign({}, t); delete c.crossed; return c; }));
  });
  draw(); renderRois(); renderTools(); renderMeasures();
})();
