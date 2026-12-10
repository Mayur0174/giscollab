# User guide

*One Map. One Team. Real-Time Collaboration.*

QGIS Collab lets your team annotate the same satellite image at the same time. Each person loads the image in
their own QGIS. Annotations, cursors and live drawings are shared through the collaboration server.

## The panel

Open it with the **QGIS Collab** toolbar button. The **home page** offers *Create Room*, *Join Room*,
*Server settings*, *Help* and shows the server address and the plugin version.

The first time, open **Server settings**, enter the address your administrator gave you and press
**Test connection**. You can also set your default display name there.

## Creating a room (host)

1. Load the satellite image.
2. Press **Create Room** and fill in:
   - **Project name**, which everyone sees;
   - **Your display name**;
   - **Room secret key**: 5 digits. Press *Generate* for a random one, then confirm it;
   - **Maximum participants**: 2–10;
   - **Annotation CRS**: the coordinate system the annotations are stored in, usually the image's CRS;
   - **Layer organisation**: one layer with a class field, or one layer per class;
   - **Annotation classes** with their colours. You can change them later.
3. Press **Create Room**. The 5-digit **Room ID** is shown. Use **Copy Room ID** or **Copy invitation**. The
   invitation does *not* contain the key: send the key separately, for example by phone.
4. Press **Enter Room**.

Your **host capability** is stored securely in QGIS, protected by the QGIS master password. If QGIS cannot
store it, a one-time **recovery token** is shown. Save it in a password manager: it is the only way to get
host control back from another computer.

## Joining a room

1. Load the same satellite image.
2. Press **Join Room**, type the **Room ID** and press **Find Room**. You see the project name, how many people
   are in the room and whether it is open.
3. Enter the **room key** (hidden as you type) and your **display name**, then press **Join Collaboration**.

Too many wrong keys temporarily block attempts from your connection. Wait and try again, or ask the host for
the key.

## The workspace

- **Header**: project name, Room ID (with *Copy ID*), your role (Host or Participant) and the connection
  state: ● *Connected*, *Connecting*, *Reconnecting*, *Synchronizing*, *Conflict detected* or *Save failed*.
- **Participants**: everyone's colour, name, role and what they are doing ("Drawing Building", "Editing",
  "Viewing", or offline).
- **Annotate**: the class selector and the Draw, Edit, Delete, Stop, Undo, Redo, Delete selected and
  Attributes buttons.
- **View**: show or hide teammates' cursors and drawing previews, share or stop sharing your own cursor, and
  choose the layer organisation for your own screen.
- **Project**: History, Export, Import, Image check, Room settings (host only), Leave room.
- **Unsynchronised changes**: appears only when some of your changes are waiting to be saved or were refused.

The annotations appear in the Layers panel in the group **"QGIS Collab – <project> (<Room ID>)"**. The layers
are read-only: all changes go through the plugin's tools so they can be shared safely.

## Drawing polygons

1. Choose a **class**, press **Draw**.
2. **Click** to add vertices. Teammates see your polygon appear in your colour as you draw, including the
   rubber band to your mouse.
3. **Backspace** removes the last vertex.
4. **Right-click**, **double-click** or **Enter** finishes the polygon. **Esc** cancels it.

Snapping follows the room's settings (vertex/segment, tolerance in pixels). If the polygon is invalid, for
example if it crosses itself, has too few vertices or lies outside the project boundary, the problem is
highlighted in red with a marker at its location. The drawing stays open so you can fix it.

If QGIS crashes in the middle of a drawing, the plugin offers to continue the unfinished drawing next time you
enter the room.

## Editing

1. Press **Edit** and click an annotation. It is **locked** for you: teammates see who is editing it and cannot
   change it at the same time.
2. **Drag** a vertex to move it, **double-click** an edge to add a vertex, **right-click** a vertex (or hover
   it and press **Delete**) to remove it. Teammates see your changes live.
3. **Enter** saves. **Esc** cancels and releases the lock.

If someone else is editing the annotation, you are told who. If your lock expired, for example after a long
pause or a disconnection, press Enter again: the plugin re-acquires the lock and saves. If a teammate changed
the annotation first, the **conflict** dialog lets you keep their version or apply your change on top. Their
version stays in History either way.

To change the **class or attributes** of an annotation, select it with the QGIS selection tool and press
**Attributes…**.

## Deleting

Press **Delete** and click an annotation, or select several with the QGIS selection tool and press
**Delete selected**. Deleted annotations can be restored from History.

The host can prevent participants from editing or deleting other people's annotations
(*Room settings → Permissions*).

## Undo and redo

**Undo** and **Redo** apply to *your own* changes, one at a time: create, edit, delete and restore. They never
overwrite newer work by a teammate. If someone changed the annotation after you, undo is refused with an
explanation. Undo becomes available as soon as the server has confirmed your last change.

## History

**History…** lists every change: who made it, what kind of change (created, modified, reclassified, deleted,
restored), when, and the version. You can filter by the selected annotation, participant, class or
operation. **Restore this version** creates a *new* revision with the old shape, class and attributes. Nothing
is erased from history.

## Connection problems and offline work

- The plugin reconnects automatically and fetches everything you missed.
- While offline you can keep **drawing new annotations**, unless the host disabled this. They are stored on
  your computer, shown in the *Unsaved annotations (pending sync)* layer, and uploaded when the connection
  returns. Editing and deleting need a connection, because they need locks and the latest versions.
- If the server refuses a change, it appears under **Unsynchronised changes** with the reason. Use **Retry**
  (with the latest version), **Discard** or **Zoom**.
- Leaving a room, or QGIS closing, never loses unsaved changes. They are sent the next time you join.

## Satellite image check

Press **Image check…** and choose your image layer. The plugin compares its coordinate system, extent, pixel
size, dimensions and band count with the room's reference image, using metadata only. The host can set the
reference with **Set as the room's reference image**.

## Export and import

- **Export…** writes GeoJSON or GeoPackage in the room CRS or WGS 84, for all annotations, the selected ones,
  or the visible extent, filtered by class.
- **Import…** reads polygons from a loaded layer or a file. You confirm the source coordinate system, then map
  features to classes: everything into one class, or by an attribute with a value-to-class table. Choose
  whether to copy attributes and skip duplicates and invalid polygons. **Preview** shows what would be
  imported. **Import** applies it. The host decides whether participants may import.

## Host controls (Room settings)

- **General**: rename the room, change the participant limit, lock or unlock the room. A locked room accepts
  no new people.
- **Permissions**: whether participants may edit or delete others' annotations, export, import, restore
  history, or manage classes.
- **Collaboration**: default layer organisation, snapping, cursor and preview visibility, live update rate
  (10–20 updates per second), offline mode, multi-part polygons, project boundary (from the canvas extent or
  a selected annotation).
- **Participants**: remove a participant, or offer host control to someone. They must accept.
- **Security**: change the room key, optionally disconnecting everyone else. Close the room, or close and
  archive it.
- **Classes…** (from the Annotate box): add, edit and delete classes, including vertex limits, minimum area
  and overlap rules.

## Leaving

Press **Leave room**. The annotation layers are removed from your project. Use Export first if you want a
local copy. Your teammates continue. You can rejoin at any time with the Room ID and key.
