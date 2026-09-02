# picogui picogame backend: `App` bootstraps picogame (Scene + one full-screen StripDraw + input +
# clock) and delegates the stack/dispatch/theme/dirty to picogui.Session. The StripDraw paints the top
# screen through Session.draw_top; each tick polls input, dispatches, and repaints at most once per tick.
#
# `zoom=N` renders the UI at 1/N of the panel and lets the engine blow it up N times (glyphs, frames,
# bars, the scrollbar - everything). The screen is painted in SLICES: one small Canvas of `band` logical
# rows is drawn through Session.draw_top (the same band call the StripDraw makes), shown through a
# scale-N Sprite and pushed with pg.render() - StripDraw's banding done by hand, with the Sprite as the
# upscaler. The slice buffer is the App's own idle strip buffer B (the Scene never refreshes under
# zoom), so on an SPI board zoom costs no extra RAM; a Framebuffer target (no strip buffers) allocates
# W/N * band * 2 bytes. The font's shape stays terminalio.FONT (the C text path takes only a
# BuiltinFont); zoom is how this backend gets a bigger one.
import picogame as pg
import picogui as ui


class _BuiltinButtons:
    """Wraps the built-in picogame_input.Buttons as a pump(app) source, so the built-in and the
    developer-supplied input paths BOTH go through run_pump -> the public facade verbs (no backend
    reaching into Session internals, and per-tick coalescing for free)."""
    def pump(self, app):
        app.btn.poll()
        k = app._key()
        if k == "U":
            app.up()
        elif k == "D":
            app.down()
        elif k == "L":
            app.left()
        elif k == "R":
            app.right()
        elif k == "A":
            app.ok()
        elif k == "B":
            app.back()


class App(ui._AppFacade):
    """picogui on picogame. Owns the Scene + StripDraw + Buttons; the stack/dispatch/theme live in
    self.session and the whole input API (up/down/.../push/pop/W/H/th) comes from ui._AppFacade."""
    def __init__(self, theme=None, background=None, btn=None, matrix=None, exit_on_root_back=True,
                 zoom=1):
        """Input comes from picogame_input.Buttons (reads UP/DOWN/LEFT/RIGHT/A/B). With no args it
        auto-picks a settings.toml matrix or the board profile; override with btn=<Buttons-like> or a
        scanned matrix={...} (forwarded to picogame_input.Buttons(matrix=...); see its docs).
        `zoom=2` (or 3, 4) shows the whole UI N times bigger: the logical screen becomes
        W//N x H//N (app.W/app.H), so widgets that need a wide screen - the grid `Keyboard` - may not
        fit any more; `picogui_keyboard_row.RowKeyboard` is the one-row alternative for small screens."""
        import board
        import picogame_game
        import picogame_input
        theme = theme or ui.Theme()
        self.scene, self.bufA, self.bufB = picogame_game.setup(
            background=theme.bg if background is None else background)
        if btn is not None:
            self.btn = btn
        elif matrix is not None:
            self.btn = picogame_input.Buttons(matrix=matrix)
        else:
            self.btn = picogame_input.Buttons()
        _w, _h = picogame_game.screen()
        if zoom < 1:
            raise ValueError("zoom must be >= 1")
        self.zoom = zoom
        self.PW, self.PH = _w, _h                   # panel size (session.W/H are the LOGICAL size)
        if zoom > 1:
            _w, _h = _w // zoom, _h // zoom
        self.session = ui.Session(theme, _w, _h,
                                  exit_on_root_back=exit_on_root_back)
        self.source = None                          # optional input source (run(source=...)); else Buttons
        self._btns = _BuiltinButtons()              # the built-in Buttons wrapped as a pump() source
        if zoom == 1:
            self.strip = pg.StripDraw(self._draw, 0, 0, _w, _h, always_dirty=False)
            self.scene.add(self.strip)
            return
        # Sliced zoom (see the module header). The slice = `band` logical rows; the buffer is strip
        # buffer B when setup() made one (idle: the Scene has no layers and is never refreshed), sized
        # to it, else a fresh W*8*2 one (Framebuffer targets return None for both buffers).
        self.strip = None
        buf = self.bufB
        if buf is not None and len(buf) >= _w * 2:
            band = min(_h, len(buf) // (_w * 2))
        else:
            band = min(_h, 8)
            buf = bytearray(_w * band * 2)
        self._band = band
        self._zcv = pg.Canvas(_w, band, buffer=buf)                 # picogui draws here (C text)...
        self._zsp = pg.Sprite(pg.Bitmap(buf, _w, band), 0, 0)      # ...and the compositor reads it back
        self._zsp.scale = zoom                                      # integer scale -> the upscale fast path

    def _draw(self, view, vx, vy, vw, vh):
        self.session.draw_top(view, vx, vy, vh)     # vh -> off-band culling in the Views

    def touch(self, x, y):
        """Panel pixel -> logical pixel under zoom (Session.touch drops taps outside (0,0)-(W,H), and
        W,H are the logical size)."""
        z = self.zoom
        return self._do(self.session.touch, x // z, y // z)

    # -- lifecycle: no-op takeover for surface parity with rgb/mono/fb. picogame owns its own Scene
    # (from picogame_game.setup), so there is no host display to take over / hand back.
    def acquire(self):
        pass

    def release(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    # -- controller facade (delegate to Session, then reflect+clear its dirty flag onto the strip) ---
    def _flush(self):
        d = self.session.peek_dirty()
        if not d:
            return
        if self.strip is None:
            self._flush_zoom(d)
            return
        if d == "full":
            self.strip.invalidate()
        else:
            # The StripDraw dirty accumulator UNIONS sub-rects (firmware picogame_dirty_union), so
            # invalidating each span builds a bounding box that is never worse than full and much smaller
            # for the common case: a focus move now marks two ADJACENT rows -> Session.mark merges them
            # into one span -> a 2-row box, not the whole screen. Far-apart spans just degrade to ~full.
            W = self.session.W
            for y0, y1 in d:
                self.strip.invalidate(0, y0, W, y1 - y0)
        # Failure model differs from rgb/dispbase: here the dirty is TRANSFERRED to the StripDraw's own
        # accumulator (engine-owned) and the Session is acked now; the actual push is scene.refresh() in
        # tick(). So on a refresh failure the invalidation is retained by the ENGINE (the strip stays
        # dirty and repaints next refresh), not by the Session - the guarantee lives one layer down.
        self.session.ack_dirty()

    def _flush_zoom(self, d):
        # Paint + push only the slices a dirty span touches. Each slice: clear to bg (picogui fills only
        # the focused rows itself), draw the logical rows [by, by+bh) - the identical band call the
        # StripDraw path makes - then render the sprite over the matching zoom*bh panel rows. Unlike
        # the StripDraw path this push is synchronous, so the Session is acked after the last slice.
        s, z, b = self.session, self.zoom, self._band
        w, h, bg = s.W, s.H, s.th.bg
        cv, sp = self._zcv, self._zsp
        disp, buf = self.scene.display, self.bufA
        if d == "full":
            d = ((0, h),)
        for y0, y1 in d:
            for by in range(y0 - y0 % b, y1, b):
                bh = min(b, h - by)
                cv.fill_rect(0, 0, w, bh, bg)
                s.draw_top(cv, 0, by, bh)
                sp.y = by * z
                # background=bg: a zoom that doesn't divide the panel leaves a few columns the
                # sprite can't cover (320//3*3 = 318) - they get the theme's bg, like the
                # leftover bottom rows do from setup(), not render()'s default black.
                pg.render(disp, [sp], buf, 0, by * z, self.PW, (by + bh) * z, background=bg)
        s.ack_dirty()

    def render(self):
        """Force a full repaint + push (parity with rgb/dispbase render()). Marks the strip and refreshes
        the Scene now (under zoom the slices are pushed directly)."""
        self.session.invalidate()
        self._flush()
        if self.strip is not None:
            self.scene.refresh()

    def _key(self):
        b = self.btn
        if b.repeat(b.UP):
            return "U"
        if b.repeat(b.DOWN):
            return "D"
        if b.repeat(b.LEFT):                        # repeat: hold to keep adjusting sliders/ints/grids
            return "L"
        if b.repeat(b.RIGHT):
            return "R"
        if b.just_pressed(b.A):                     # actions stay single-press (no auto-fire)
            return "A"
        if b.just_pressed(b.B):
            return "B"
        return None

    def tick(self):
        # both the developer source and the built-in buttons go through run_pump -> public verbs ->
        # coalesced into at most one _flush this tick
        self.run_pump(self.source if self.source is not None else self._btns)
        if self.strip is not None:
            self.scene.refresh()                    # composite + push at most once per tick

    def run(self, root, source=None, fps=30):
        """Run the UI loop (arg order matches the displayio/oled backends). Returns when app.exit() or
        back on the root screen ends it. With `source` (any object with pump(app) - your encoder/button
        reader; see examples/encoder_demo.py) input comes from it instead of the built-in
        picogame_input.Buttons. `fps` caps the loop rate (input poll), not the draw rate - the UI repaints
        only on change; picogame_clock.Clock deadline-paces it (a slow frame adds no extra sleep). The App
        owns its own Scene (from picogame_game.setup), so nothing else composites into it; the last frame
        stays on screen after run() returns until run() is called again."""
        import picogame_clock
        self.source = source
        self.session.start(root)
        self._flush()                               # initial paint (marks the strip; tick refreshes)
        clock = picogame_clock.Clock(fps)
        while self.session.running:
            self.tick()
            clock.tick()
