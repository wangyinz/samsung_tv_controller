use AppleScript version "2.4"
use framework "AppKit"
use scripting additions

property statusItem : missing value
property statusMenu : missing value
property fullMenuItems : {}
property controllerLine : missing value
property volumeLine : missing value
property volumeSlider : missing value
property volumeValueLabel : missing value
property volumeNotice : missing value
property volumeTimer : missing value
property volumeSession : ""
property pendingVolumeID : ""
property pendingVolumeTime : 0
property appDir : ""

on run
    set appDir to POSIX path of (path to application support from user domain) & "QN990FController/"
    set statusItem to current application's NSStatusBar's systemStatusBar's statusItemWithLength:(current application's NSVariableStatusItemLength)
    my buildStatusMenu()
    set volumeTimer to current application's NSTimer's timerWithTimeInterval:1 target:me selector:"refreshVolumeTimer:" userInfo:(missing value) repeats:true
    current application's NSRunLoop's mainRunLoop()'s addTimer:volumeTimer forMode:(current application's NSRunLoopCommonModes)
    my refreshStatus()
end run

on buildStatusMenu()
    set fullMenuItems to {}
    statusItem's button's setTitle:"TV"
    statusItem's button's setToolTip:"Left-click: TV volume. Right-click: controller menu."

    set statusMenu to current application's NSMenu's alloc()'s initWithTitle:"Samsung TV Picture Controller"
    set controllerLine to current application's NSMenuItem's alloc()'s initWithTitle:"Controller: loading" action:(missing value) keyEquivalent:""
    controllerLine's setEnabled:false
    my addFullMenuItem(controllerLine)
    set volumeLine to current application's NSMenuItem's alloc()'s initWithTitle:"Volume: loading" action:(missing value) keyEquivalent:""
    volumeLine's setEnabled:false
    my addFullMenuItem(volumeLine)
    set volumeView to current application's NSView's alloc()'s initWithFrame:{{0, 0}, {290, 65}}
    set volumeValueLabel to current application's NSTextField's labelWithString:"TV volume: loading"
    volumeValueLabel's setFrame:{{16, 39}, {260, 20}}
    volumeView's addSubview:volumeValueLabel
    set volumeSlider to current application's NSSlider's alloc()'s initWithFrame:{{16, 7}, {258, 28}}
    volumeSlider's setMinValue:0
    volumeSlider's setMaxValue:100
    volumeSlider's setTarget:me
    volumeSlider's setAction:"volumeChanged:"
    volumeSlider's setContinuous:true
    -- NSEventMask: left drag (1 << 6), left up (1 << 2), key down (1 << 10).
    -- These macro constants are not exported through the AppleScript bridge.
    volumeSlider's sendActionOn:1092
    volumeSlider's setAccessibilityLabel:"TV volume"
    volumeSlider's setEnabled:false
    volumeView's addSubview:volumeSlider
    set sliderItem to current application's NSMenuItem's alloc()'s init()
    sliderItem's setView:volumeView
    statusMenu's addItem:sliderItem
    set volumeNotice to current application's NSMenuItem's alloc()'s initWithTitle:"" action:(missing value) keyEquivalent:""
    volumeNotice's setEnabled:false
    statusMenu's addItem:volumeNotice
    my addFullMenuItem(current application's NSMenuItem's separatorItem())
    my addFullMenuItem(my actionItem("Settings…", "openSettings:"))
    my addFullMenuItem(my actionItem("Repair Input Monitoring…", "repairInputMonitoring:"))
    my addFullMenuItem(my actionItem("Bind Current TV Audio Output…", "bindAudioOutput:"))
    my addFullMenuItem(my actionItem("Rebind HDMI TV…", "rebindHDMITV:"))
    if (current application's NSFileManager's defaultManager()'s fileExistsAtPath:(appDir & "IP-Remote.command")) as boolean then
        my addFullMenuItem(my actionItem("TV controls and pairing…", "openIPRemote:"))
    end if
    my addFullMenuItem(my actionItem("Reauthorize SmartThings…", "reauthorizeSmartThings:"))
    my addFullMenuItem(my actionItem("Restart Controller", "restartController:"))
    my addFullMenuItem(my actionItem("Open Controller Log", "openLog:"))
    my addFullMenuItem(current application's NSMenuItem's separatorItem())
    my addFullMenuItem(my actionItem("Quit Controller", "quitController:"))
    statusMenu's setDelegate:me
    -- A permanently attached menu consumes clicks before the button action.
    statusItem's setMenu:(missing value)
    statusItem's button's setTarget:me
    statusItem's button's setAction:"statusItemClicked:"
    -- NSEventMaskLeftMouseUp (1 << 2) | NSEventMaskRightMouseUp (1 << 4).
    statusItem's button's sendActionOn:20
end buildStatusMenu

on addFullMenuItem(menuItem)
    statusMenu's addItem:menuItem
    set end of fullMenuItems to menuItem
end addFullMenuItem

on wantsFullMenu(eventType, modifierFlags)
    -- Right-click and Control-click open the full menu. Non-mouse activation
    -- (including accessibility actions) also keeps recovery commands reachable.
    if eventType is not 2 then return true
    return ((modifierFlags div 262144) mod 2) is 1 -- NSEventModifierFlagControl
end wantsFullMenu

on prepareStatusMenu(showFullMenu)
    repeat with menuItem in fullMenuItems
        menuItem's setHidden:(not showFullMenu)
    end repeat
end prepareStatusMenu

on statusItemClicked_(sender)
    set clickEvent to current application's NSApp's currentEvent()
    set showFullMenu to true
    if clickEvent is not missing value then
        set showFullMenu to my wantsFullMenu(clickEvent's type() as integer, clickEvent's modifierFlags() as integer)
    end if
    my prepareStatusMenu(showFullMenu)
    my showStatusMenu()
end statusItemClicked_

on showStatusMenu()
    -- Let NSStatusItem anchor either menu below the system menu bar. A generic
    -- pop-up at button coordinates anchors the content, not the menu's outer
    -- frame, and can overlap the bar when the first visible item is our slider.
    statusItem's setMenu:statusMenu
    try
        statusItem's button's performClick:(missing value)
    on error errorMessage number errorNumber
        statusItem's setMenu:(missing value)
        error errorMessage number errorNumber
    end try
end showStatusMenu

on menuDidClose_(sender)
    -- Restore custom click routing after tracking ends; a permanent attachment
    -- would make the next left/right click reopen the previous menu mode.
    statusItem's setMenu:(missing value)
end menuDidClose_

on readJSON(fileName)
    set jsonData to current application's NSData's dataWithContentsOfFile:(appDir & fileName)
    if jsonData is missing value then return missing value
    return current application's NSJSONSerialization's JSONObjectWithData:jsonData options:0 |error|:(missing value)
end readJSON

on refreshVolume()
    -- Do not move the thumb while the user is dragging it.
    if (current application's NSEvent's pressedMouseButtons()) is not 0 then return
    set info to my readJSON("volume-status.json")
    set controllerInfo to my readJSON("status.json")
    set isAvailable to false
    if info is not missing value and controllerInfo is not missing value then
        set isAvailable to ((info's objectForKey:"available") as boolean) and ((controllerInfo's objectForKey:"running") as boolean)
        set isAvailable to isAvailable and (((info's objectForKey:"pid") as integer) is ((controllerInfo's objectForKey:"pid") as integer))
        set newSession to (info's objectForKey:"session") as text
        if newSession is not volumeSession then
            set pendingVolumeID to ""
            set volumeSession to newSession
        end if
    end if
    volumeSlider's setEnabled:isAvailable
    if info is missing value then
        volumeValueLabel's setStringValue:"TV volume: unavailable"
        volumeNotice's setTitle:"Start or update the controller to use the slider."
        return
    end if
    if pendingVolumeID is not "" then
        if ((info's objectForKey:"request_id") as text) is pendingVolumeID then
            set pendingVolumeID to ""
        else if (current application's NSDate's timeIntervalSinceReferenceDate()) - pendingVolumeTime < 60 and isAvailable then
            return
        else
            set pendingVolumeID to ""
            volumeNotice's setTitle:"No response; restart the controller and try again."
            return
        end if
    end if
    set level to info's objectForKey:"value"
    set prefixText to "TV volume: "
    if isAvailable and (level is missing value or (level's isKindOfClass:(current application's NSNull)) as boolean) then
        set level to info's objectForKey:"display_estimate"
        set prefixText to "TV volume: ≈"
    end if
    if level is not missing value and (level's isKindOfClass:(current application's NSNumber)) as boolean then
        volumeSlider's setIntegerValue:(level as integer)
        volumeValueLabel's setStringValue:(prefixText & (level as integer) & " / 100")
    else
        volumeValueLabel's setStringValue:"TV volume: unknown"
    end if
    if isAvailable then
        volumeNotice's setTitle:((info's objectForKey:"message") as text)
    else
        set notice to (info's objectForKey:"message") as text
        if notice is "" then set notice to "Controller is stopped."
        volumeNotice's setTitle:notice
    end if
end refreshVolume

on volumeChanged_(sender)
    set targetVolume to sender's integerValue() as integer
    volumeValueLabel's setStringValue:("TV volume: " & targetVolume & " / 100")
    if (current application's NSEvent's pressedMouseButtons()) is not 0 then return
    if volumeSession is "" then return
    set requestID to current application's NSUUID's UUID()'s UUIDString() as text
    set requestData to current application's NSMutableDictionary's alloc()'s init()
    requestData's setObject:volumeSession forKey:"session"
    requestData's setObject:requestID forKey:"id"
    requestData's setObject:targetVolume forKey:"value"
    requestData's setObject:(current application's NSDate's alloc()'s init()'s timeIntervalSince1970()) forKey:"created_at"
    set jsonData to current application's NSJSONSerialization's dataWithJSONObject:requestData options:0 |error|:(missing value)
    if jsonData's writeToFile:(appDir & "volume-request.json") atomically:true then
        set pendingVolumeID to requestID
        set pendingVolumeTime to current application's NSDate's timeIntervalSinceReferenceDate()
        volumeNotice's setTitle:("Setting TV volume to " & targetVolume & "…")
    else
        volumeNotice's setTitle:"Could not submit the volume change."
    end if
end volumeChanged_

on refreshVolumeTimer_(sender)
    my refreshVolume()
end refreshVolumeTimer_

on menuWillOpen_(sender)
    my refreshStatus()
    -- Separate from a slider write. Opening a menu must never set a volume.
    if volumeSession is not "" then
        set sessionText to current application's NSString's stringWithString:volumeSession
        sessionText's writeToFile:(appDir & "volume-read.request") atomically:true encoding:(current application's NSUTF8StringEncoding) |error|:(missing value)
    end if
end menuWillOpen_

on actionItem(itemTitle, selectorName)
    set menuItem to current application's NSMenuItem's alloc()'s initWithTitle:itemTitle action:selectorName keyEquivalent:""
    menuItem's setTarget:me
    return menuItem
end actionItem

on plistValue(filePath, keyName, fallbackValue)
    try
        return do shell script "/usr/bin/plutil -extract " & quoted form of keyName & " raw -o - " & quoted form of filePath
    on error
        return fallbackValue
    end try
end plistValue

on refreshStatus()
    set controllerInfo to my readJSON("status.json")
    set controllerState to my plistValue(appDir & "status.json", "state", "stopped")
    set volumeState to my plistValue(appDir & "health.json", "volume_control_state", "unknown")
    set volumeMessage to my plistValue(appDir & "health.json", "volume_control_message", "No volume status is available.")
    set controllerDisplay to controllerState
    if controllerInfo is not missing value then
        set lastAction to controllerInfo's objectForKey:"last_action"
        if controllerState is "hdmi_disconnected" then
            set controllerDisplay to "TV HDMI disconnected; connect/bind TV HDMI"
        else if controllerState is "picture_off" then
            set controllerDisplay to "Picture Off request sent; screen unverified"
        else if controllerState is "error" and lastAction is not missing value and (lastAction as text) is "blank_failed" then
            set retryPending to controllerInfo's objectForKey:"off_retry_pending"
            set pictureConfirmation to controllerInfo's objectForKey:"picture_confirmation"
            if retryPending is not missing value and (retryPending as boolean) then
                set controllerDisplay to "Picture Off failed; retry pending"
            else if pictureConfirmation is not missing value and (pictureConfirmation as text) is "rejected" then
                set controllerDisplay to "Picture Off failed"
            else
                set controllerDisplay to "Picture Off outcome unknown"
            end if
        end if
    end if
    controllerLine's setTitle:("Controller: " & controllerDisplay)
    volumeLine's setTitle:("Volume: " & volumeMessage)
    if controllerState is "authorization_required" or controllerState is "error" or controllerState is "stopped" then
        statusItem's button's setTitle:"TV×"
    else if controllerState is "hdmi_disconnected" or volumeState is "hdmi_disconnected" or volumeState is "input_permission_required" or volumeState is "binding_required" or volumeState is "error" then
        statusItem's button's setTitle:"TV!"
    else
        statusItem's button's setTitle:"TV"
    end if
    my refreshVolume()
end refreshStatus

on idle
    my refreshStatus()
    return 3
end idle

on openSettings_(sender)
    do shell script "/usr/bin/osascript -l JavaScript " & quoted form of (appDir & "ConfigureUI.js") & " >/dev/null 2>&1 &"
end openSettings_

on repairInputMonitoring_(sender)
    do shell script "/usr/bin/open " & quoted form of (appDir & "RepairInputMonitoring.command")
end repairInputMonitoring_

on bindAudioOutput_(sender)
    my openSettings_(sender)
end bindAudioOutput_

on rebindHDMITV_(sender)
    my openSettings_(sender)
end rebindHDMITV_

on openIPRemote_(sender)
    do shell script "/usr/bin/open " & quoted form of (appDir & "IP-Remote.command")
end openIPRemote_

on reauthorizeSmartThings_(sender)
    do shell script "/usr/bin/open " & quoted form of (appDir & "Reauthorize.command")
end reauthorizeSmartThings_

on restartController_(sender)
    do shell script "/bin/launchctl kickstart -k gui/" & (do shell script "/usr/bin/id -u") & "/local.qn990f.picture-controller"
end restartController_

on openLog_(sender)
    do shell script "/usr/bin/open " & quoted form of (appDir & "controller.log")
end openLog_

on quitController_(sender)
    set userID to do shell script "/usr/bin/id -u"
    try
        do shell script "/bin/launchctl bootout gui/" & userID & "/local.qn990f.picture-controller"
    end try
    current application's NSApp's terminate:me
end quitController_
