# Bezier Curve Editor

Use the curve button in the Timeline, Dope Sheet, or Graph Editor header to open a curve editor on the right. Each press opens another editor with its own curve and view. From the Timeline, the new editor takes the right-hand quarter of the Timeline area. You can also select **Bezier Curve Editor** from Blender’s editor-type selector. Its **View** menu contains zoom, **Handle Labels**, and **Open Preset File**.

- Drag the divider all the way right to hide presets; drag it back to show them. The graph scales uniformly without stretching either axis.
- **Speed** overlays a translucent trace beneath the value curve. In **Bounce**, use **Mirror** to switch between Ease In and Ease Out.
- **Click to Place Handle** is on by default; click in the Bezier graph to move the nearest handle, or drag either handle directly. **Animate Graph** is off by default.

- With **Animate Graph** on, clicks ease the handle into place. Grabbing a handle interrupts that movement; wheel zoom is always immediate.
- **Apply Curve** is undoable. Alt+click applies only the first handle (leaving the first key), Ctrl+click only the second (arriving at the next key).
- **Copy Sel.** reads any key: Bezier (including Auto handles), Elastic, Bounce, and Blender's easing types (Sine, Quad, Cubic, Quart, Quint, Expo, Circ, Back) as their closest Bezier shape.
- A starter preset library is created on first use. If the preset file has an error, presets are shown but never overwritten until the file is fixed.

- **Stagger tab**: one bar per object or bone with selected keys, in channel order. Shape the spacing with the curve's two handles (Bezier presets work too), choose **Align** First or Last key, and **Range**: the selection's length or a frame count (click it again to type). **Set Stagger** moves the keys to whole frames in one undo step; **Key > Stagger Keys** does the same from the Dope Sheet or Graph Editor.
- **Alt+E** in the Dope Sheet or Graph Editor applies the curve of the editor docked to it (or the one you used last). It is also in their **Key** menu.
- Hold **Alt** while dragging a Bezier handle to mirror the other one, for a symmetric ease.
- **Curve points**: double-click the Bezier curve to add a point there (the shape doesn't change until you drag it); double-click it or press X to remove it. Its two handles stay aligned; hold Alt to break them. Applying inserts one key per point in each selected segment. Re-applying replaces those keys, **Copy Sel.** reads them back as points, and presets keep them.
- New editors start from the curve you used last, and the curve is saved with the .blend file.

Tests: `blender -b --factory-startup --python-exit-code 1 --python tests/test_curve_ops.py` and, with a window, `blender --factory-startup --python tests/test_editor_gui.py`
