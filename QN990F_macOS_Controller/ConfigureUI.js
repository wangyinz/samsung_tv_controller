// Native macOS settings window, run through JavaScript for Automation.
ObjC.import("AppKit");

function shellQuote(value) {
    return "'" + String(value).replace(/'/g, "'\\''") + "'";
}

function alert(title, detail) {
    const dialog = $.NSAlert.alloc.init;
    dialog.messageText = title;
    dialog.informativeText = detail;
    return dialog;
}

function field(view, label, y, value) {
    const caption = $.NSTextField.labelWithString(label);
    caption.frame = $.NSMakeRect(0, y + 28, 450, 18);
    view.addSubview(caption);
    const input = $.NSTextField.alloc.initWithFrame($.NSMakeRect(0, y, 450, 24));
    input.stringValue = value;
    input.setAccessibilityLabel(label);
    view.addSubview(input);
    return input;
}

function checkbox(view, title, y, value) {
    const input = $.NSButton.alloc.initWithFrame($.NSMakeRect(0, y, 450, 26));
    input.setButtonType($.NSButtonTypeSwitch);
    input.title = title;
    input.state = value ? 1 : 0;
    view.addSubview(input);
    return input;
}

function makeDialog(payload) {
    const config = payload.settings;
    const isCloud = config.control_method === "smartthings";
    const dialog = alert("Samsung TV Picture Controller", isCloud
        ? "Connection uses SmartThings. Open the installer to change the connection or select another TV."
        : "Connection uses the TV’s local network address.");
    const view = $.NSView.alloc.initWithFrame($.NSMakeRect(0, 0, 450, isCloud ? 307 : 361));

    const tvIp = isCloud ? null : field(view, "TV IP address", 311, config.tv_ip || "");
    const idle = field(view, "Idle minutes (0 disables automatic Picture Off)", 249,
        String(config.idle_minutes === undefined ? 10 : config.idle_minutes));
    const hotkey = field(view, "Global shortcut (for example Ctrl+Cmd+P)", 189, config.hotkey || "Ctrl+Cmd+P");
    const respect = checkbox(view, "Respect macOS media and display-sleep assertions", 149,
        config.respect_display_required !== false);
    const volume = checkbox(view, "Integrate system and TV volume keys", 119,
        config.enable_volume_control !== false);
    const mouse = checkbox(view, "Allow mouse movement to wake the picture", 89,
        config.enable_mouse_move_wake === true);

    const bindAudio = checkbox(view, "Bind the current TV sound output", 59, false);

    const displayLabel = $.NSTextField.labelWithString("HDMI TV binding");
    displayLabel.frame = $.NSMakeRect(0, 32, 450, 18);
    view.addSubview(displayLabel);
    const display = $.NSPopUpButton.alloc.initWithFramePullsDown($.NSMakeRect(0, 2, 450, 28), false);
    display.setAccessibilityLabel("HDMI TV binding");
    display.addItemWithTitle(config.tv_hdmi_edid_sha256 ? "Keep current binding" : "Leave unbound");
    payload.displays.forEach((item) => {
        display.addItemWithTitle("Samsung " + item.product + " · " + item.edid_sha256.slice(0, 12));
    });
    view.addSubview(display);

    dialog.accessoryView = view;
    dialog.addButtonWithTitle("Save Settings");
    dialog.addButtonWithTitle("Cancel");
    return {
        dialog,
        form() {
            const index = Number(display.indexOfSelectedItem) - 1;
            return {
                tv_ip: tvIp ? ObjC.unwrap(tvIp.stringValue) : "",
                idle_minutes: ObjC.unwrap(idle.stringValue),
                hotkey: ObjC.unwrap(hotkey.stringValue),
                respect_display_required: Number(respect.state) === 1,
                enable_volume_control: Number(volume.state) === 1,
                enable_mouse_move_wake: Number(mouse.state) === 1,
                bind_audio: Number(bindAudio.state) === 1,
                hdmi: index < 0 ? "" : payload.displays[index].edid_sha256,
                snapshot: payload.snapshot
            };
        }
    };
}

function run(args) {
    const app = $.NSApplication.sharedApplication;
    if (args[0] === "--smoke") {
        const fixture = {settings: {hotkey: "Ctrl+Cmd+P", control_method: "lan"}, displays: [], snapshot: "test"};
        if (makeDialog(fixture).form().hotkey !== "Ctrl+Cmd+P") throw Error("Settings form failed");
        if (makeDialog({settings: {control_method: "smartthings"}, displays: [], snapshot: "test"}).form().tv_ip !== "") {
            throw Error("SmartThings form exposed a TV IP field");
        }
        return "macOS settings form smoke passed";
    }
    const host = Application.currentApplication();
    host.includeStandardAdditions = true;
    app.setActivationPolicy($.NSApplicationActivationPolicyRegular);
    app.activateIgnoringOtherApps(true);
    const appDir = ObjC.unwrap($.NSHomeDirectory()) + "/Library/Application Support/QN990FController";
    const python = appDir + "/venv/bin/python";
    if (!$.NSFileManager.defaultManager.isExecutableFileAtPath(python)) {
        alert("Controller is not installed", "Open the Samsung TV Picture Controller installer first.").runModal;
        return;
    }
    const backend = [python, "-B", appDir + "/configure_settings.py"].map(shellQuote).join(" ");
    let ui;
    try {
        ui = makeDialog(JSON.parse(host.doShellScript(backend + " read")));
    } catch (error) {
        alert("Could not open settings", error.message).runModal;
        return;
    }
    while (Number(ui.dialog.runModal) === 1000) {
        const form = ui.form();
        if (form.hdmi) {
            const confirmation = alert("Bind this HDMI display?", "Confirm it is the exact Samsung TV this controller should operate.");
            confirmation.addButtonWithTitle("Bind TV");
            confirmation.addButtonWithTitle("Back");
            if (Number(confirmation.runModal) !== 1000) continue;
        }
        try {
            if (form.bind_audio) {
                const audio = JSON.parse(host.doShellScript(backend + " audio"));
                const confirmation = alert("Bind this audio output?", audio.name + " · " + audio.manufacturer);
                confirmation.addButtonWithTitle("Bind Audio Output");
                confirmation.addButtonWithTitle("Back");
                if (Number(confirmation.runModal) !== 1000) continue;
                form.audio_uid = audio.uid;
            }
            const message = host.doShellScript(backend + " save " + shellQuote(JSON.stringify(form)));
            alert("Settings saved", message).runModal;
            return;
        } catch (error) {
            alert("Could not save settings", error.message).runModal;
        }
    }
}
