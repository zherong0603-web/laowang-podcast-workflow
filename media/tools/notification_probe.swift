// Native background notification probe. Default mode is read-only and never asks for permission.
import Foundation
import UserNotifications
import Darwin

func report(_ value: [String: Any], code: Int32 = 0) -> Never {
    if let data = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]),
       let string = String(data: data, encoding: .utf8) { print(string) }
    exit(code)
}
let center = UNUserNotificationCenter.current()
let args = CommandLine.arguments
let mode = args.count > 1 ? args[1] : "--settings"
center.getNotificationSettings { settings in
    let names = ["notDetermined", "denied", "authorized", "provisional"]
    var result: [String: Any] = [
        "bundle_id": Bundle.main.bundleIdentifier ?? "missing",
        "authorization": names.indices.contains(settings.authorizationStatus.rawValue) ? names[settings.authorizationStatus.rawValue] : "unknown",
        "authorization_raw": settings.authorizationStatus.rawValue,
        "alert_setting": settings.alertSetting.rawValue,
        "sound_setting": settings.soundSetting.rawValue,
        "notification_center_setting": settings.notificationCenterSetting.rawValue,
        "alert_style": settings.alertStyle.rawValue,
        "visible_banner_verified": false,
    ]
    if mode == "--settings" { report(result) }
    if mode == "--verify-delivered", args.count == 3 {
        // This API is scoped by macOS to this application's notifications.
        // Never return titles, bodies, or identifiers other than the requested ID.
        center.getDeliveredNotifications { notifications in
            result["request_id"] = args[2]
            result["recorded_in_notification_center"] = notifications.contains { $0.request.identifier == args[2] }
            result["evidence_limit"] = "A matching system record does not prove banner visibility or human attention."
            report(result)
        }
        return
    }
    if mode == "--request-authorization" {
        center.requestAuthorization(options: [.alert, .sound]) { granted, error in
            result["permission_granted"] = granted
            result["permission_error"] = error?.localizedDescription ?? NSNull()
            report(result, code: granted ? 0 : 2)
        }
        return
    }
    guard mode == "--send", args.count == 5 else {
        result["error"] = "usage: --settings | --request-authorization | --verify-delivered ID | --send ID TITLE BODY"
        report(result, code: 64)
    }
    guard settings.authorizationStatus == .authorized, settings.alertSetting == .enabled else {
        result["status"] = "BLOCKED_BY_HUMAN"
        result["reason"] = "Native notification authorization and alerts must be enabled. No permission prompt was shown."
        report(result, code: 2)
    }
    let content = UNMutableNotificationContent()
    content.title = args[3]
    content.body = args[4]
    content.sound = UNNotificationSound.default
    let request = UNNotificationRequest(identifier: args[2], content: content, trigger: nil)
    center.add(request) { error in
        result["request_id"] = args[2]
        result["submission_accepted"] = error == nil
        result["submission_error"] = error?.localizedDescription ?? NSNull()
        result["evidence_limit"] = "Submission receipt does not prove banner visibility or human attention."
        report(result, code: error == nil ? 0 : 1)
    }
}
let timeoutSeconds = mode == "--request-authorization" ? 120.0 : 15.0
DispatchQueue.global().asyncAfter(deadline: .now() + timeoutSeconds) {
    report(["status": "BLOCKED_BY_TOOL", "reason": "Native notification API timed out", "visible_banner_verified": false], code: 3)
}
RunLoop.main.run()
