import AppKit
import Combine
import Darwin
import Foundation
import Sparkle
import SwiftUI

private enum ProductBrand {
    static let name = "DeepOri Bridge"
    static let edition = "for macOS"
    static let systemRequirement = "macOS 13+"
    static let purpose = "连接 Codex 与飞书"
    static let tagline = "通过飞书继续 Mac 上已有的 Codex Task"
    static let localPromise = "仅在这台 Mac 上运行，Codex 内容不会经过第三方服务器。"
    static let codexSetupPrompt = """
    请使用 $deepori-bridge-setup 配置这台 Mac 上的 DeepOri Bridge。

    首页已经添加并验证飞书 Bot。请先只读检查，再尽可能自动完成后续配置。不要让我把 App Secret 发到 Codex 对话、终端参数、文件或日志中；App Secret 只能由 DeepOri Bridge 和 macOS 钥匙串管理。

    飞书机器人必须使用 Skill 中定义的四个一级菜单和十二个“推送事件”子菜单。逐项保持菜单名称、顺序和 Event Key 完全一致，不要自行改名、省略或新增。

    仅在真正需要人工确认时暂停，并明确告诉我现在要做什么：
    1. 飞书登录、验证码或二次验证；
    2. 批准权限或发布飞书应用版本；
    3. 选择每位用户可以访问的具体 Codex 项目。

    不要默认开放全部项目。完成后请验证 DeepOri Bridge 已开启、三个飞书事件消费者正常，并引导我完成一次飞书文字往返测试。
    """
}

private enum PromLightCompatibility {
    static let hardware = "PromLight"
    static let verifiedDeviceVersion = "0.1.3"
    static let verifiedReleaseNumber = 19
    static let builtInHelperVersion = "1"
    static let legacyRelayAppVersion = "0.2.3"
}

private func acknowledgeLegacyUpdateLaunchIfRequested() {
    let arguments = ProcessInfo.processInfo.arguments
    guard let pathIndex = arguments.firstIndex(of: "--update-launch-ack-path"),
          let nonceIndex = arguments.firstIndex(of: "--update-launch-ack-nonce"),
          arguments.indices.contains(pathIndex + 1),
          arguments.indices.contains(nonceIndex + 1) else {
        return
    }
    let nonce = arguments[nonceIndex + 1]
    guard nonce.count == 32,
          nonce.allSatisfy({ $0.isHexDigit }) else {
        return
    }
    let root = URL(fileURLWithPath: "/tmp", isDirectory: true)
        .appendingPathComponent("codex-feishu-bridge-\(getuid())", isDirectory: true)
    let directory = root.appendingPathComponent(
        "app-launch-ack-\(nonce)",
        isDirectory: true
    )
    let expected = directory.appendingPathComponent("ready.json")
        .standardizedFileURL
    let destination = URL(fileURLWithPath: arguments[pathIndex + 1])
        .standardizedFileURL
    guard destination == expected,
          let attributes = try? FileManager.default.attributesOfItem(
              atPath: directory.path
          ),
          let owner = attributes[.ownerAccountID] as? NSNumber,
          owner.uint32Value == getuid(),
          let permissions = attributes[.posixPermissions] as? NSNumber,
          permissions.intValue & 0o077 == 0 else {
        return
    }
    let payload: [String: String] = [
        "nonce": nonce,
        "version": Bundle.main.object(
            forInfoDictionaryKey: "CFBundleShortVersionString"
        ) as? String ?? "",
        "build": Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion")
            as? String ?? "",
    ]
    guard let data = try? JSONSerialization.data(withJSONObject: payload) else {
        return
    }
    try? data.write(to: destination, options: .atomic)
}

private struct CommandResult {
    let status: Int32
    let output: String
}

private struct AuthorizedUserDraft: Identifiable {
    let id: UUID
    var name: String
    var openID: String
    var projects: String
    var desktopFirst: Bool

    init(id: UUID = UUID(), name: String = "", openID: String = "", projects: String = "*", desktopFirst: Bool = false) {
        self.id = id
        self.name = name
        self.openID = openID
        self.projects = projects
        self.desktopFirst = desktopFirst
    }
}

private struct AccessRequestDraft: Identifiable {
    var id: String { openID }
    let name: String
    let openID: String
}

private struct PromLightDeviceDraft: Identifiable {
    var id: String { relayRef }
    let relayRef: String
    let label: String
    let product: String
    let deviceVersion: String
    let releaseNumber: Int?
    let boundOwnerOpenID: String?
}

private struct CodexUsageItem: Identifiable {
    let id: String
    let name: String
    let windowLabel: String
    let remainingPercent: Int
    let resetsAt: Date?
}

private struct BridgeHealthSnapshot {
    let activeConsumers: Int
    let activeRuns: Int
    let pendingInputs: Int
    let pendingDeliveries: Int
    let pendingTaskCreations: Int
    let maxConcurrentRuns: Int
    let lastFeishuEventAt: Date?
    let codexUsage: [CodexUsageItem]
    let codexUsageUpdatedAt: Date?

    static let empty = BridgeHealthSnapshot(
        activeConsumers: 0,
        activeRuns: 0,
        pendingInputs: 0,
        pendingDeliveries: 0,
        pendingTaskCreations: 0,
        maxConcurrentRuns: 2,
        lastFeishuEventAt: nil,
        codexUsage: [],
        codexUsageUpdatedAt: nil
    )
}

private enum BridgeUpdateError: LocalizedError {
    case message(String)

    var errorDescription: String? {
        switch self {
        case .message(let text): text
        }
    }
}

private final class BridgeController: @unchecked Sendable {
    let supportDirectory = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/Codex Feishu Bridge", isDirectory: true)

    var configURL: URL { supportDirectory.appendingPathComponent("config.json") }
    var stateURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".codex/feishu-bridge/state.json")
    }
    var runtimeStatusURL: URL {
        stateURL.deletingLastPathComponent().appendingPathComponent("runtime-status.json")
    }
    var logURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".codex/log/feishu-bridge.log")
    }
    private var bundledBridgeDirectory: URL? {
        Bundle.main.resourceURL?.appendingPathComponent("bridge", isDirectory: true)
    }

    private var bundledCodexSetupSkillDirectory: URL? {
        Bundle.main.resourceURL?
            .appendingPathComponent("CodexSkills", isDirectory: true)
            .appendingPathComponent("deepori-bridge-setup", isDirectory: true)
    }

    var isInstalled: Bool {
        guard FileManager.default.fileExists(atPath: configURL.path),
              let bundledBridgeDirectory else {
            return false
        }
        let runtimeFiles = [
            "feishu_codex_bridge.py": "bridge.py",
            "control.sh": "control.sh",
            "diagnose.sh": "diagnose.sh",
            "uninstall.sh": "uninstall.sh",
            "lark-cli": "lark-cli",
            "promlight-helper": "promlight-helper",
        ]
        return runtimeFiles.allSatisfy { bundledName, installedName in
            let bundled = bundledBridgeDirectory.appendingPathComponent(bundledName)
            let installed = supportDirectory.appendingPathComponent(installedName)
            guard let bundledData = try? Data(contentsOf: bundled),
                  let installedData = try? Data(contentsOf: installed) else {
                return false
            }
            return bundledData == installedData
        }
    }

    @discardableResult
    func install() -> CommandResult {
        guard let script = bundledBridgeDirectory?.appendingPathComponent("install.sh") else {
            return CommandResult(status: 1, output: "安装资源不存在")
        }
        return run(script.path, [])
    }

    @discardableResult
    func updateRuntimeWithHealthRollback() -> CommandResult {
        guard let script = bundledBridgeDirectory?.appendingPathComponent("runtime_update.sh") else {
            return CommandResult(status: 1, output: "后台组件更新资源不存在")
        }
        return run(script.path, [])
    }

    func installCodexSetupSkill() -> CommandResult {
        let fileManager = FileManager.default
        guard let source = bundledCodexSetupSkillDirectory,
              fileManager.fileExists(
                atPath: source.appendingPathComponent(".deepori-bridge-managed").path
              ) else {
            return CommandResult(status: 1, output: "App 内置的 Codex 配置助手不存在。")
        }

        let codexDirectory = fileManager.homeDirectoryForCurrentUser
            .appendingPathComponent(".codex", isDirectory: true)
        let skillsDirectory = codexDirectory.appendingPathComponent("skills", isDirectory: true)
        let destination = skillsDirectory.appendingPathComponent(
            "deepori-bridge-setup",
            isDirectory: true
        )
        for path in [codexDirectory, skillsDirectory, destination]
        where fileManager.fileExists(atPath: path.path) {
            let values = try? path.resourceValues(forKeys: [.isSymbolicLinkKey])
            if values?.isSymbolicLink == true {
                return CommandResult(status: 1, output: "Codex Skill 目录是符号链接，已停止自动安装。")
            }
        }
        if fileManager.fileExists(atPath: destination.path),
           !fileManager.fileExists(
            atPath: destination.appendingPathComponent(".deepori-bridge-managed").path
           ) {
            return CommandResult(
                status: 1,
                output: "检测到非 DeepOri Bridge 管理的同名 Skill，未自动覆盖。"
            )
        }

        let identifier = UUID().uuidString
        let staging = skillsDirectory.appendingPathComponent(
            ".deepori-bridge-setup-install-\(identifier)",
            isDirectory: true
        )
        let backup = skillsDirectory.appendingPathComponent(
            ".deepori-bridge-setup-backup-\(identifier)",
            isDirectory: true
        )
        do {
            try fileManager.createDirectory(
                at: skillsDirectory,
                withIntermediateDirectories: true
            )
            try fileManager.copyItem(at: source, to: staging)
            let hadExisting = fileManager.fileExists(atPath: destination.path)
            if hadExisting {
                try fileManager.moveItem(at: destination, to: backup)
            }
            do {
                try fileManager.moveItem(at: staging, to: destination)
            } catch {
                if hadExisting, fileManager.fileExists(atPath: backup.path) {
                    try? fileManager.moveItem(at: backup, to: destination)
                }
                throw error
            }
            if fileManager.fileExists(atPath: backup.path) {
                try? fileManager.removeItem(at: backup)
            }
            return CommandResult(status: 0, output: "Codex 配置助手已安装。")
        } catch {
            if fileManager.fileExists(atPath: staging.path) {
                try? fileManager.removeItem(at: staging)
            }
            return CommandResult(status: 1, output: "安装 Codex 配置助手失败：\(error.localizedDescription)")
        }
    }

    func openCodexDesktop() -> CommandResult {
        guard let launchURL = URL(string: "codex://"),
              NSWorkspace.shared.open(launchURL) else {
            return CommandResult(status: 1, output: "没有找到 Codex Desktop，请先安装或手动打开。")
        }
        return CommandResult(status: 0, output: "Codex Desktop 已打开。")
    }

    func control(_ action: String) -> CommandResult {
        run(supportDirectory.appendingPathComponent("control.sh").path, [action])
    }

    func diagnose() -> CommandResult {
        run(supportDirectory.appendingPathComponent("diagnose.sh").path, [])
    }

    func promLightInventory() -> CommandResult {
        run(
            "/usr/bin/python3",
            [supportDirectory.appendingPathComponent("bridge.py").path, "--promlight-status-json"]
        )
    }

    func bindPromLight(openID: String, relayRef: String, name: String) -> CommandResult {
        guard let data = try? JSONSerialization.data(
            withJSONObject: ["open_id": openID, "relay_ref": relayRef, "name": name],
            options: []
        ), let input = String(data: data, encoding: .utf8) else {
            return CommandResult(status: 1, output: "无法准备提示灯绑定请求。")
        }
        return run(
            "/usr/bin/python3",
            [supportDirectory.appendingPathComponent("bridge.py").path, "--promlight-bind-json"],
            standardInput: input,
            redacting: relayRef
        )
    }

    func uninstallKeepingData() -> CommandResult {
        guard let script = bundledBridgeDirectory?.appendingPathComponent("uninstall.sh") else {
            return CommandResult(status: 1, output: "卸载资源不存在")
        }
        return run(script.path, ["--keep-data"])
    }

    func configureLarkProfile(
        profile: String,
        appID: String,
        appSecret: String
    ) -> CommandResult {
        guard let cli = bundledBridgeDirectory?.appendingPathComponent("lark-cli") else {
            return CommandResult(status: 1, output: "App 内置 lark-cli 不存在")
        }
        return run(
            cli.path,
            [
                "config", "init",
                "--name", profile,
                "--app-id", appID,
                "--app-secret-stdin",
                "--brand", "feishu",
                "--lang", "zh_cn",
            ],
            standardInput: appSecret + "\n",
            redacting: appSecret
        )
    }

    func checkLarkProfile(_ profile: String) -> CommandResult {
        guard let cli = bundledBridgeDirectory?.appendingPathComponent("lark-cli") else {
            return CommandResult(status: 1, output: "App 内置 lark-cli 不存在")
        }
        return run(cli.path, ["--profile", profile, "doctor"])
    }

    func discoverFeishuUser(_ profile: String, challenge: String) -> CommandResult {
        guard let cli = bundledBridgeDirectory?.appendingPathComponent("lark-cli") else {
            return CommandResult(status: 1, output: "App 内置 lark-cli 不存在")
        }
        let result = run(
            cli.path,
            [
                "--profile", profile,
                "event", "consume", "im.message.receive_v1",
                "--as", "bot",
                "--max-events", "1",
                "--timeout", "2m",
            ]
        )
        guard result.status == 0 else {
            return CommandResult(
                status: result.status,
                output: result.output.isEmpty ? "飞书消息监听启动失败。" : result.output
            )
        }
        for line in result.output.split(whereSeparator: \.isNewline) {
            guard let data = String(line).data(using: .utf8),
                  let object = try? JSONSerialization.jsonObject(with: data),
                  let sender = findP2PUser(in: object, challenge: challenge) else {
                continue
            }
            return CommandResult(status: 0, output: sender)
        }
        return CommandResult(
            status: 1,
            output: "两分钟内没有收到 Bot 单聊消息。请确认应用已发布并订阅 im.message.receive_v1 后重试。"
        )
    }

    private func findP2PUser(in value: Any, challenge: String) -> String? {
        if let object = value as? [String: Any] {
            if let sender = object["sender_id"] as? String,
               sender.hasPrefix("ou_"),
               object["sender_type"] as? String == "user",
               object["chat_type"] as? String == "p2p",
               messageText(object["content"]) == challenge {
                return sender
            }
            for nested in object.values {
                if let sender = findP2PUser(in: nested, challenge: challenge) {
                    return sender
                }
            }
        } else if let values = value as? [Any] {
            for nested in values {
                if let sender = findP2PUser(in: nested, challenge: challenge) {
                    return sender
                }
            }
        }
        return nil
    }

    private func messageText(_ value: Any?) -> String? {
        if let object = value as? [String: Any], let text = object["text"] as? String {
            return text.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        guard let raw = value as? String else { return nil }
        if let data = raw.data(using: .utf8),
           let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let text = object["text"] as? String {
            return text.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return raw.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    func isRunning() -> Bool {
        control("status").output.trimmingCharacters(in: .whitespacesAndNewlines) == "on"
    }

    func isLoginAutostartEnabled() -> Bool {
        control("autostart-status").output
            .trimmingCharacters(in: .whitespacesAndNewlines) == "on"
    }

    func readConfig() -> [String: Any] {
        guard let data = try? Data(contentsOf: configURL),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return [:]
        }
        return object
    }

    func codexProjectNames() -> [String] {
        guard let script = bundledBridgeDirectory?.appendingPathComponent("feishu_codex_bridge.py") else {
            return []
        }
        let result = run("/usr/bin/python3", ["-B", script.path, "--desktop-project-names-json"])
        guard result.status == 0,
              let names = try? JSONDecoder().decode([String].self, from: Data(result.output.utf8)) else {
            return []
        }
        return names.sorted { $0.localizedStandardCompare($1) == .orderedAscending }
    }

    func writeConfig(_ config: [String: Any]) throws {
        let data = try JSONSerialization.data(withJSONObject: config, options: [.prettyPrinted, .sortedKeys])
        var payload = data
        payload.append(0x0A)
        try payload.write(to: configURL, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: configURL.path)
    }

    func pendingAccessRequests() -> [AccessRequestDraft] {
        guard let data = try? Data(contentsOf: stateURL),
              let state = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let requests = state["access_requests"] as? [[String: Any]] else {
            return []
        }
        return requests.compactMap { request in
            guard let openID = request["open_id"] as? String,
                  openID.hasPrefix("ou_") else {
                return nil
            }
            return AccessRequestDraft(
                name: request["name"] as? String ?? "",
                openID: openID
            )
        }
    }

    private func desktopHandoffs(_ state: [String: Any]) -> (waiting: Int, running: Int) {
        let recoveries = state["recoverable_runs"] as? [String: [String: Any]] ?? [:]
        var waiting = 0, running = 0
        for (id, entry) in recoveries where entry["backend"] as? String == "desktop-queue" {
            if id.hasPrefix("pending:") { waiting += 1 } else { running += 1 }
        }
        return (waiting, running)
    }

    func healthSnapshot() -> BridgeHealthSnapshot {
        let state = readJSONObject(at: stateURL)
        let handoffs = desktopHandoffs(state)
        let runtime = readJSONObject(at: runtimeStatusURL)
        let pendingInputs = (state["pending_inputs"] as? [Any])?.count ?? 0
        let pendingDeliveries = (state["pending_replies"] as? [Any])?.count ?? 0
        let pendingTaskCreations = (state["pending_task_creations"] as? [String: Any])?.count ?? 0
        let lastEvent = (runtime["last_feishu_event_at"] as? NSNumber)?.doubleValue ?? 0
        let usage = runtime["codex_usage"] as? [String: Any] ?? [:]
        let usageUpdatedAt = (usage["updated_at"] as? NSNumber)?.doubleValue ?? 0
        let usageItems = (usage["buckets"] as? [[String: Any]] ?? []).flatMap { bucket in
            let bucketID = String(describing: bucket["id"] ?? "codex")
            let name = String(describing: bucket["name"] ?? "Codex")
            return (bucket["windows"] as? [[String: Any]] ?? []).enumerated().compactMap {
                (index, window) -> CodexUsageItem? in
                guard let remaining = (window["remaining_percent"] as? NSNumber)?.intValue else {
                    return nil
                }
                let minutes = (window["window_minutes"] as? NSNumber)?.intValue ?? 0
                let reset = (window["resets_at"] as? NSNumber)?.doubleValue ?? 0
                let label: String
                if minutes == 10_080 {
                    label = "每周"
                } else if minutes > 0, minutes.isMultiple(of: 60) {
                    label = "\(minutes / 60) 小时"
                } else if minutes > 0 {
                    label = "\(minutes) 分钟"
                } else {
                    label = "额度"
                }
                return CodexUsageItem(
                    id: "\(bucketID)-\(index)",
                    name: name,
                    windowLabel: label,
                    remainingPercent: min(100, max(0, remaining)),
                    resetsAt: reset > 0 ? Date(timeIntervalSince1970: reset) : nil
                )
            }
        }
        return BridgeHealthSnapshot(
            activeConsumers: (runtime["active_consumers"] as? NSNumber)?.intValue ?? 0,
            activeRuns: ((runtime["active_runs"] as? NSNumber)?.intValue ?? 0) + handoffs.running,
            pendingInputs: pendingInputs + handoffs.waiting,
            pendingDeliveries: pendingDeliveries,
            pendingTaskCreations: pendingTaskCreations,
            maxConcurrentRuns: (runtime["max_concurrent_runs"] as? NSNumber)?.intValue
                ?? (readConfig()["max_concurrent_runs"] as? NSNumber)?.intValue
                ?? 2,
            lastFeishuEventAt: lastEvent > 0 ? Date(timeIntervalSince1970: lastEvent) : nil,
            codexUsage: usageItems,
            codexUsageUpdatedAt: usageUpdatedAt > 0
                ? Date(timeIntervalSince1970: usageUpdatedAt)
                : nil
        )
    }

    func isUpdateInstallationSafe() -> Bool {
        let fileManager = FileManager.default
        let bridgeRunning = isRunning()
        if fileManager.fileExists(atPath: stateURL.path) {
            guard let data = try? Data(contentsOf: stateURL),
                  let state = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  (state["recoverable_runs"] == nil || state["recoverable_runs"] is [String: [String: Any]]),
                  desktopHandoffs(state) == (0, 0),
                  (state["claimed_inputs"] == nil || (state["claimed_inputs"] as? [String: Any])?.isEmpty == true),
                  (state["pending_inputs"] == nil || state["pending_inputs"] is [Any]),
                  (state["pending_replies"] == nil || state["pending_replies"] is [Any]),
                  (state["pending_task_creations"] == nil
                    || state["pending_task_creations"] is [String: Any]),
                  (state["pending_inputs"] as? [Any] ?? []).isEmpty,
                  (state["pending_replies"] as? [Any] ?? []).isEmpty,
                  (state["pending_task_creations"] as? [String: Any] ?? [:]).isEmpty else {
                return false
            }
        } else if bridgeRunning {
            return false
        }
        guard bridgeRunning else { return true }
        guard let data = try? Data(contentsOf: runtimeStatusURL),
              let runtime = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let activeRuns = runtime["active_runs"] as? NSNumber,
              CFGetTypeID(activeRuns) != CFBooleanGetTypeID() else {
            return false
        }
        return activeRuns.intValue == 0
    }

    private func readJSONObject(at url: URL) -> [String: Any] {
        guard let data = try? Data(contentsOf: url),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return [:]
        }
        return object
    }

    func removeAccessRequests(openIDs: Set<String>) throws {
        guard !openIDs.isEmpty else { return }
        guard let script = bundledBridgeDirectory?.appendingPathComponent("feishu_codex_bridge.py") else {
            throw BridgeUpdateError.message("App 内置桥接脚本不存在。")
        }
        let payload = try JSONSerialization.data(withJSONObject: openIDs.sorted())
        guard let input = String(data: payload, encoding: .utf8) else {
            throw BridgeUpdateError.message("无法编码授权申请更新。")
        }
        let result = run(
            script.path,
            ["--remove-access-requests"],
            standardInput: input,
            redacting: nil
        )
        if result.status != 0 {
            throw BridgeUpdateError.message(
                result.output.isEmpty ? "无法安全更新授权申请。" : result.output
            )
        }
    }

    private func run(_ executable: String, _ arguments: [String]) -> CommandResult {
        run(executable, arguments, standardInput: nil, redacting: nil)
    }

    private func run(
        _ executable: String,
        _ arguments: [String],
        standardInput: String?,
        redacting secret: String?
    ) -> CommandResult {
        guard FileManager.default.isExecutableFile(atPath: executable) else {
            return CommandResult(status: 1, output: "找不到可执行文件：\(executable)")
        }
        let process = Process()
        let pipe = Pipe()
        let inputPipe = Pipe()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        process.standardOutput = pipe
        process.standardError = pipe
        if standardInput != nil {
            process.standardInput = inputPipe
        }
        do {
            try process.run()
            if let standardInput {
                inputPipe.fileHandleForWriting.write(Data(standardInput.utf8))
                try? inputPipe.fileHandleForWriting.close()
            }
            process.waitUntilExit()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            var output = String(data: data, encoding: .utf8) ?? ""
            if let secret, !secret.isEmpty {
                output = output.replacingOccurrences(of: secret, with: "[REDACTED]")
            }
            return CommandResult(
                status: process.terminationStatus,
                output: output
            )
        } catch {
            return CommandResult(status: 1, output: error.localizedDescription)
        }
    }
}

@MainActor
private final class SparkleUpdateCoordinator: NSObject, SPUUpdaterDelegate {
    private static let legacyPreferenceKey = "automaticAppUpdatesEnabled"
    private static let activationCheckMinimumInterval: TimeInterval = 60
    private static let bridgeActivityCheckMinimumInterval: TimeInterval = 6 * 60 * 60

    private let bridge: BridgeController
    private var pendingInstallationHandlers: [() -> Void] = []
    private var lastActivationCheckAt: Date?
    private var lastObservedBridgeEventAt: Date?
    private var lastObservedUpdateSafe: Bool?
    private var bridgeStateWatcher: DispatchSourceFileSystemObject?
    var onBridgeBecameIdle: (() -> Void)?
    var shouldHoldPendingInstallation: (() -> Bool)?
    private lazy var controller = SPUStandardUpdaterController(
        startingUpdater: false,
        updaterDelegate: self,
        userDriverDelegate: nil
    )

    init(bridge: BridgeController) {
        self.bridge = bridge
        super.init()
    }

    var automaticUpdatesEnabled: Bool {
        controller.updater.automaticallyDownloadsUpdates
    }

    var hasPendingInstallation: Bool {
        !pendingInstallationHandlers.isEmpty
    }

    func start() -> String? {
        do {
            try controller.updater.start()
        } catch {
            return error.localizedDescription
        }
        controller.updater.automaticallyChecksForUpdates = false
        let defaults = UserDefaults.standard
        if let legacyPreference = defaults.object(
            forKey: Self.legacyPreferenceKey
        ) as? Bool {
            controller.updater.automaticallyDownloadsUpdates = legacyPreference
            defaults.removeObject(forKey: Self.legacyPreferenceKey)
        }
        lastObservedBridgeEventAt = bridge.healthSnapshot().lastFeishuEventAt
        lastObservedUpdateSafe = bridge.isUpdateInstallationSafe()
        startBridgeStateWatcher()
        if controller.updater.canCheckForUpdates {
            controller.updater.checkForUpdatesInBackground()
        }
        return nil
    }

    func setAutomaticUpdatesEnabled(_ enabled: Bool) {
        controller.updater.automaticallyDownloadsUpdates = enabled
    }

    func checkForUpdates() {
        controller.checkForUpdates(nil)
    }

    func checkForUpdatesAfterActivation() {
        let now = Date()
        guard controller.updater.canCheckForUpdates,
              !controller.updater.sessionInProgress,
              lastActivationCheckAt.map({
                  now.timeIntervalSince($0) >= Self.activationCheckMinimumInterval
              }) ?? true,
              controller.updater.lastUpdateCheckDate.map({
                  now.timeIntervalSince($0)
                    >= Self.activationCheckMinimumInterval
              }) ?? true else { return }
        lastActivationCheckAt = now
        controller.updater.checkForUpdatesInBackground()
    }

    func waitForBridgeToBecomeIdle() {
        lastObservedUpdateSafe = false
    }

    private func startBridgeStateWatcher() {
        guard bridgeStateWatcher == nil else { return }
        let stateDirectory = bridge.stateURL.deletingLastPathComponent()
        let descriptor = Darwin.open(stateDirectory.path, O_EVTONLY)
        guard descriptor >= 0 else { return }
        let watcher = DispatchSource.makeFileSystemObjectSource(
            fileDescriptor: descriptor,
            eventMask: [.write, .rename, .delete],
            queue: .main
        )
        watcher.setEventHandler { [weak self] in
            self?.bridgeStateDidChange()
        }
        watcher.setCancelHandler {
            Darwin.close(descriptor)
        }
        bridgeStateWatcher = watcher
        watcher.resume()
    }

    private func bridgeStateDidChange() {
        let installationSafe = bridge.isUpdateInstallationSafe()
        let becameIdle = installationSafe && lastObservedUpdateSafe == false
        lastObservedUpdateSafe = installationSafe
        if becameIdle {
            onBridgeBecameIdle?()
        }
        if !pendingInstallationHandlers.isEmpty,
           installationSafe,
           shouldHoldPendingInstallation?() != true {
            let handlers = pendingInstallationHandlers
            pendingInstallationHandlers.removeAll()
            DispatchQueue.main.async {
                guard self.bridge.isUpdateInstallationSafe() else {
                    self.pendingInstallationHandlers.append(contentsOf: handlers)
                    return
                }
                handlers.forEach { $0() }
            }
        }

        guard let eventAt = bridge.healthSnapshot().lastFeishuEventAt,
              eventAt != lastObservedBridgeEventAt else { return }
        lastObservedBridgeEventAt = eventAt
        guard controller.updater.canCheckForUpdates,
              !controller.updater.sessionInProgress,
              controller.updater.lastUpdateCheckDate.map({
                  Date().timeIntervalSince($0)
                    >= Self.bridgeActivityCheckMinimumInterval
              }) ?? true else { return }
        controller.updater.checkForUpdatesInBackground()
    }

    private func releasePendingInstallationIfSafe() {
        if bridge.isUpdateInstallationSafe() {
            bridgeStateDidChange()
        }
    }

    func updater(
        _ updater: SPUUpdater,
        willInstallUpdateOnQuit item: SUAppcastItem,
        immediateInstallationBlock immediateInstallHandler: @escaping () -> Void
    ) -> Bool {
        pendingInstallationHandlers.append(immediateInstallHandler)
        releasePendingInstallationIfSafe()
        return true
    }

    func updater(
        _ updater: SPUUpdater,
        shouldPostponeRelaunchForUpdate item: SUAppcastItem,
        untilInvokingBlock installHandler: @escaping () -> Void
    ) -> Bool {
        guard !bridge.isUpdateInstallationSafe() else { return false }
        pendingInstallationHandlers.append(installHandler)
        return true
    }
}

@MainActor
private final class BridgeViewModel: ObservableObject {
    private let bridge: BridgeController
    private let updater: SparkleUpdateCoordinator
    private var runtimeSynchronizationEnabled = false
    private var runtimeSynchronizationAttemptedWhileIdle = false
    private var pendingApplicationTerminationReply: (() -> Void)?
    private var applicationTerminationApproved = false

    @Published var isRunning = false
    @Published var loginAutostartEnabled = false
    @Published var profileName = "codex-notify"
    @Published var authorizedUserCount = 0
    @Published var health = BridgeHealthSnapshot.empty
    @Published var pendingAccessRequests: [AccessRequestDraft] = []
    @Published var showBotSetup = false
    @Published var showConnectionSetup = false
    @Published var showConfiguration = false
    @Published var showDiagnosis = false
    @Published var showPromLightSettings = false
    @Published var diagnosisPassed = false
    @Published var diagnosisText = ""
    @Published var alertTitle = ""
    @Published var alertMessage: String?
    @Published var automaticUpdatesEnabled = true

    @Published var draftProfile = "codex-notify"
    @Published var draftUsers = [AuthorizedUserDraft()]
    @Published var draftChats = ""
    @Published var draftCurrentTaskEventKey = "current_task"
    @Published var draftEventKey = "select_task"
    @Published var draftNewTaskEventKey = "new_task"
    @Published var draftArchiveTaskEventKey = "archive_task"
    @Published var draftUsageEventKey = "codex_usage"
    @Published var draftDesktopSyncEventKey = "sync_desktop"
    @Published var draftDesktopSyncSwitchEventKey = "sync_desktop_switch"
    @Published var draftTaskSubscriptionsEventKey = "task_subscriptions"
    @Published var draftTaskSettingsEventKey = "task_settings"
    @Published var draftCompactContextEventKey = "compact_task_context"
    @Published var draftPromLightEventKey = "promlight"
    @Published var draftPromLightLegendEventKey = "promlight_legend"
    @Published var draftMaxConcurrentRuns = 2
    @Published var promLightOwners: [AuthorizedUserDraft] = []
    @Published var promLightDevices: [PromLightDeviceDraft] = []
    @Published var promLightBindingCount = 0
    @Published var promLightRelayType = ""
    @Published var promLightHelperVersion = ""
    @Published var promLightRelayAppVersion = ""
    @Published var selectedPromLightRelayRef = ""
    @Published var selectedPromLightOwnerOpenID = ""
    @Published var promLightName = ""
    @Published var promLightStatus = "尚未刷新本地提示灯。"
    @Published var isRefreshingPromLight = false
    @Published var setupProfile = "codex-notify"
    @Published var setupAppID = ""
    @Published var setupAppSecret = ""
    @Published var setupResult = ""
    @Published var setupPassed = false
    @Published var botConnectionChecked = false
    @Published var setupUsesExistingProfile = false
    @Published var isConfiguringProfile = false
    @Published var isDiscoveringUser = false
    @Published var discoveredOpenID = ""
    @Published var userDiscoveryResult = ""
    @Published var availableProjects: [String] = []
    @Published var codexSetupSkillReady = false
    @Published var codexSetupStatus = ""
    private var botSetupFlow = BotSetupFlow()

    init(bridge: BridgeController) {
        self.bridge = bridge
        self.updater = SparkleUpdateCoordinator(bridge: bridge)
        self.updater.onBridgeBecameIdle = { [weak self] in
            guard let self else { return }
            if let reply = self.pendingApplicationTerminationReply {
                self.applicationTerminationApproved = true
                self.pendingApplicationTerminationReply = nil
                reply()
                return
            }
            self.runtimeSynchronizationAttemptedWhileIdle = false
            self.synchronizeRuntimeIfReady()
        }
        self.updater.shouldHoldPendingInstallation = { [weak self] in
            guard let self else { return false }
            return self.pendingApplicationTerminationReply != nil
                || self.applicationTerminationApproved
        }
        refresh()
    }

    func startUpdaterAndSynchronizeRuntime() {
        runtimeSynchronizationEnabled = true
        synchronizeRuntimeIfReady()
        if let error = updater.start() {
            presentError(title: "无法启动更新服务", message: error)
        }
        automaticUpdatesEnabled = updater.automaticUpdatesEnabled
    }

    func refresh() {
        isRunning = bridge.isRunning()
        loginAutostartEnabled = bridge.isLoginAutostartEnabled()
        let config = bridge.readConfig()
        profileName = String(describing: config["lark_profile"] ?? "codex-notify")
        let users = configuredUsers(from: config)
        authorizedUserCount = users.count
        promLightOwners = users
        pendingAccessRequests = bridge.pendingAccessRequests()
        health = bridge.healthSnapshot()
    }

    func setAutomaticUpdatesEnabled(_ enabled: Bool) {
        updater.setAutomaticUpdatesEnabled(enabled)
        automaticUpdatesEnabled = updater.automaticUpdatesEnabled
    }

    func checkForUpdates() {
        updater.checkForUpdates()
    }

    func checkForUpdatesAfterActivation() {
        updater.checkForUpdatesAfterActivation()
    }

    func delayApplicationTerminationForPendingUpdate(
        _ reply: @escaping () -> Void
    ) -> Bool {
        guard !applicationTerminationApproved else { return false }
        if pendingApplicationTerminationReply != nil {
            return true
        }
        guard updater.hasPendingInstallation,
              !bridge.isUpdateInstallationSafe() else { return false }
        pendingApplicationTerminationReply = reply
        updater.waitForBridgeToBecomeIdle()
        return true
    }

    private func synchronizeRuntimeIfReady() {
        guard runtimeSynchronizationEnabled, !bridge.isInstalled else { return }
        guard bridge.isUpdateInstallationSafe() else {
            runtimeSynchronizationAttemptedWhileIdle = false
            return
        }
        guard !runtimeSynchronizationAttemptedWhileIdle else { return }
        runtimeSynchronizationAttemptedWhileIdle = true
        let result = bridge.updateRuntimeWithHealthRollback()
        if result.status == 0 {
            runtimeSynchronizationAttemptedWhileIdle = false
        } else if result.status == 75 {
            alertTitle = "App 已更新"
            alertMessage = "当前后台组件来自旧版本，不能安全自动排空。App 已正常升级；请在方便时停止一次桥接运行，后台组件会自动同步。"
        } else {
            presentError(
                title: "安装后台组件失败",
                message: result.output.isEmpty ? "请稍后在 Bridge 空闲时重试。" : result.output
            )
        }
    }

    func refreshPromLightDevices() {
        guard !isRefreshingPromLight else { return }
        isRefreshingPromLight = true
        promLightStatus = "正在读取本机 PromLight…"
        let controller = bridge
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let result = controller.promLightInventory()
            var devices: [PromLightDeviceDraft] = []
            var bindingCount = 0
            var relayType = ""
            var helperVersion = ""
            var relayAppVersion = ""
            if result.status == 0,
               let data = result.output.data(using: .utf8),
               let payload = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                relayType = String(describing: payload["relay_type"] ?? "")
                helperVersion = String(describing: payload["helper_version"] ?? "")
                relayAppVersion = String(describing: payload["relay_app_version"] ?? "")
                let bindings = payload["bindings"] as? [[String: Any]] ?? []
                bindingCount = bindings.count
                let ownersByRelay = Dictionary(
                    uniqueKeysWithValues: bindings.compactMap { item -> (String, String)? in
                        guard let relay = item["relay_ref"] as? String,
                              !relay.isEmpty,
                              let owner = item["owner_open_id"] as? String else { return nil }
                        return (relay, owner)
                    }
                )
                devices = (payload["devices"] as? [[String: Any]] ?? []).compactMap { item in
                    guard let relay = item["relay_ref"] as? String, !relay.isEmpty else { return nil }
                    let label = (item["label"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
                    return PromLightDeviceDraft(
                        relayRef: relay,
                        label: label?.isEmpty == false ? label! : "PromLight",
                        product: String(describing: item["product"] ?? "PromLight"),
                        deviceVersion: String(describing: item["device_version"] ?? ""),
                        releaseNumber: (item["release_number"] as? NSNumber)?.intValue,
                        boundOwnerOpenID: ownersByRelay[relay]
                    )
                }
            }
            Task { @MainActor in
                guard let self else { return }
                self.isRefreshingPromLight = false
                self.promLightDevices = devices
                self.promLightBindingCount = bindingCount
                self.promLightRelayType = relayType
                self.promLightHelperVersion = helperVersion
                self.promLightRelayAppVersion = relayAppVersion
                if !devices.contains(where: { $0.relayRef == self.selectedPromLightRelayRef }) {
                    self.selectedPromLightRelayRef = devices.first?.relayRef ?? ""
                }
                let existingOpenIDs = self.promLightOwners.map(\.openID).filter { $0.hasPrefix("ou_") }
                if !existingOpenIDs.contains(self.selectedPromLightOwnerOpenID) {
                    self.selectedPromLightOwnerOpenID = existingOpenIDs.first ?? ""
                }
                self.promLightStatus = result.status == 0
                    ? (devices.isEmpty ? "没有发现在线提示灯。请先在系统蓝牙中连接 PromLight。" : "发现 \(devices.count) 盏在线提示灯。")
                    : "无法读取 PromLight。请确认 Bridge 已安装完整，并检查系统蓝牙连接。"
            }
        }
    }

    func bindSelectedPromLight() {
        let relayRef = selectedPromLightRelayRef
        let openID = selectedPromLightOwnerOpenID
        guard !relayRef.isEmpty, openID.hasPrefix("ou_") else {
            presentError(title: "无法绑定提示灯", message: "请选择一盏在线提示灯和一位已授权飞书用户。")
            return
        }
        let name = promLightName.trimmingCharacters(in: .whitespacesAndNewlines)
        let result = bridge.bindPromLight(openID: openID, relayRef: relayRef, name: name)
        if result.status != 0 {
            presentError(
                title: "提示灯绑定失败",
                message: result.output.isEmpty ? "请确认设备仍在线，并且用户已保存到桥接授权列表。" : result.output
            )
            return
        }
        promLightName = ""
        promLightStatus = "提示灯已归属到选定用户。Task 关联与重命名提示灯可继续在飞书卡片中完成。"
        refreshPromLightDevices()
    }

    func toggleBridge() {
        let action = isRunning ? "stop" : "start"
        if action == "stop" {
            let confirmation = NSAlert()
            confirmation.messageText = "停止本次桥接运行？"
            confirmation.informativeText = "停止后，飞书消息暂时无法进入 Codex。登录后自动启动的开关保持不变。"
            confirmation.alertStyle = .warning
            confirmation.addButton(withTitle: "停止本次运行")
            confirmation.addButton(withTitle: "取消")
            guard confirmation.runModal() == .alertFirstButtonReturn else { return }
        }
        let result = bridge.control(action)
        if result.status != 0 {
            presentError(
                title: action == "start" ? "开启失败" : "关闭失败",
                message: result.output
            )
        }
        refresh()
        if action == "stop", result.status == 0 {
            runtimeSynchronizationAttemptedWhileIdle = false
            synchronizeRuntimeIfReady()
            refresh()
        }
    }

    func setLoginAutostartEnabled(_ enabled: Bool) {
        let result = bridge.control(enabled ? "enable-autostart" : "disable-autostart")
        if result.status != 0 {
            presentError(
                title: "自动启动设置失败",
                message: result.output
            )
        }
        refresh()
    }

    func refreshBotConnection() {
        guard !isConfiguringProfile else { return }
        let configuredProfile = String(
            describing: bridge.readConfig()["lark_profile"] ?? "codex-notify"
        )
        setupProfile = configuredProfile
        setupAppID = ""
        setupAppSecret = ""
        setupUsesExistingProfile = true
        setupResult = "正在检查当前飞书 Bot 连接…"
        setupPassed = false
        botConnectionChecked = false
        discoveredOpenID = ""
        userDiscoveryResult = ""
        checkExistingProfile()
    }

    func prepareBotSetup(continueToConnectionSetup: Bool = false) {
        botSetupFlow.present(
            continueToConnectionSetup: continueToConnectionSetup,
            currentlyVerified: setupPassed
        )
        showBotSetup = true
        if !setupPassed {
            refreshBotConnection()
        }
    }

    func prepareConnectionSetup() {
        if setupPassed {
            showConnectionSetup = true
        } else {
            prepareBotSetup(continueToConnectionSetup: true)
        }
    }

    func dismissBotSetup() {
        let restoredVerification = botSetupFlow.cancel(currentlyVerified: setupPassed)
        if restoredVerification && !setupPassed {
            setupPassed = true
            setupUsesExistingProfile = true
            setupProfile = profileName
            setupResult = "当前 Bot 已连接。"
        }
        setupAppID = ""
        setupAppSecret = ""
        showBotSetup = false
    }

    func completeBotSetup() {
        guard setupPassed else { return }
        let shouldContinue = botSetupFlow.complete(currentlyVerified: setupPassed)
        showBotSetup = false
        if shouldContinue {
            DispatchQueue.main.async { [weak self] in
                self?.showConnectionSetup = true
            }
        }
    }

    var botSetupPrimaryTitle: String {
        botSetupFlow.shouldContinueToConnectionSetup ? "继续首次连接向导" : "完成"
    }

    func prepareCodexAssistedSetup() -> Bool {
        let result = bridge.installCodexSetupSkill()
        codexSetupSkillReady = result.status == 0
        codexSetupStatus = result.output
        if result.status != 0 {
            presentError(title: "配置助手准备失败", message: result.output)
        }
        return result.status == 0
    }

    @discardableResult
    func copyCodexSetupPrompt(openCodex: Bool) -> Bool {
        let pasteboard = NSPasteboard.general
        pasteboard.clearContents()
        guard pasteboard.setString(ProductBrand.codexSetupPrompt, forType: .string) else {
            presentError(title: "复制失败", message: "无法写入系统剪贴板，请稍后重试。")
            return false
        }
        if openCodex {
            let result = bridge.openCodexDesktop()
            if result.status != 0 {
                codexSetupStatus = "指令已复制。没有找到 Codex Desktop，请手动打开后粘贴并发送。"
                return true
            }
        }
        codexSetupStatus = openCodex
            ? "指令已复制，Codex 已打开。请在任意 Task 中粘贴并发送。"
            : "配置指令已复制。请在任意 Codex Task 中粘贴并发送。"
        return true
    }

    func checkExistingProfile() {
        guard !isConfiguringProfile else { return }
        let profile = setupProfile.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !profile.isEmpty else {
            setupUsesExistingProfile = false
            botConnectionChecked = true
            setupResult = "现有连接名称为空，请重新配置凭证。"
            return
        }
        isConfiguringProfile = true
        let controller = bridge
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let checked = controller.checkLarkProfile(profile)
            Task { @MainActor in
                guard let self else { return }
                self.isConfiguringProfile = false
                self.botConnectionChecked = true
                self.setupPassed = checked.status == 0
                if self.setupPassed, let error = self.persistSetupProfile(profile) {
                    self.setupPassed = false
                    self.setupResult = error
                } else {
                    if self.setupPassed {
                        self.setupResult = "现有连接已通过 Bot 身份与飞书网络检查，无需重新输入 App ID 或 App Secret。"
                    } else {
                        let failure = self.connectionCheckFailureMessage(checked)
                        self.setupResult = failure
                        if failure.hasPrefix("没有找到可用的本机连接") {
                            self.setupUsesExistingProfile = false
                        }
                    }
                }
            }
        }
    }

    func startCredentialReconfiguration() {
        botSetupFlow.beginCredentialReconfiguration()
        setupUsesExistingProfile = false
        setupPassed = false
        botConnectionChecked = true
        setupResult = "请输入新的 App ID 和 App Secret。"
    }

    func configureProfileAndCheck() {
        guard !isConfiguringProfile else { return }
        let profile = setupProfile.trimmingCharacters(in: .whitespacesAndNewlines)
        let appID = setupAppID.trimmingCharacters(in: .whitespacesAndNewlines)
        let appSecret = setupAppSecret
        guard !profile.isEmpty else {
            presentError(title: "无法保存连接", message: "Profile 名称不能为空。")
            return
        }
        guard appID.hasPrefix("cli_") else {
            presentError(title: "无法保存连接", message: "App ID 应以 cli_ 开头。")
            return
        }
        guard !appSecret.isEmpty else {
            presentError(title: "无法保存连接", message: "App Secret 不能为空。")
            return
        }
        setupUsesExistingProfile = false
        isConfiguringProfile = true
        setupResult = "正在写入 macOS Keychain 并检查 Bot 连接…"
        setupPassed = false
        botConnectionChecked = false
        let controller = bridge
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let configured = controller.configureLarkProfile(
                profile: profile,
                appID: appID,
                appSecret: appSecret
            )
            let checked = configured.status == 0
                ? controller.checkLarkProfile(profile)
                : configured
            Task { @MainActor in
                guard let self else { return }
                self.setupAppSecret = ""
                self.isConfiguringProfile = false
                self.botConnectionChecked = true
                if configured.status == 0 {
                    self.botSetupFlow.recordCredentialWriteSucceeded()
                }
                self.setupPassed = configured.status == 0 && checked.status == 0
                self.setupUsesExistingProfile = configured.status == 0
                if configured.status == 0, let error = self.persistSetupProfile(profile) {
                    self.setupPassed = false
                    self.setupResult = error
                } else if self.setupPassed {
                    self.setupResult = "连接信息已安全保存，Bot 身份与飞书网络检查通过。"
                } else if configured.status != 0 {
                    self.setupResult = "连接信息未能保存到 macOS 钥匙串。请重新输入 App ID 和 App Secret 后再试。"
                } else {
                    self.setupResult = self.connectionCheckFailureMessage(checked)
                }
            }
        }
    }

    func recheckProfile() {
        guard !isConfiguringProfile else { return }
        let profile = setupProfile.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !profile.isEmpty else {
            presentError(title: "无法检查连接", message: "Profile 名称不能为空。")
            return
        }
        isConfiguringProfile = true
        setupResult = "正在检查 Bot 身份与飞书网络…"
        botConnectionChecked = false
        let controller = bridge
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let checked = controller.checkLarkProfile(profile)
            Task { @MainActor in
                guard let self else { return }
                self.isConfiguringProfile = false
                self.botConnectionChecked = true
                self.setupPassed = checked.status == 0
                if self.setupPassed, let error = self.persistSetupProfile(profile) {
                    self.setupPassed = false
                    self.setupResult = error
                } else {
                    self.setupResult = self.setupPassed
                        ? "Bot 身份与飞书网络检查通过。"
                        : self.connectionCheckFailureMessage(checked)
                }
            }
        }
    }

    private func persistSetupProfile(_ profile: String) -> String? {
        var config = bridge.readConfig()
        config["lark_profile"] = profile
        do {
            try bridge.writeConfig(config)
            profileName = profile
            return nil
        } catch {
            return "Profile 已创建，但桥接配置未保存：\(error.localizedDescription)"
        }
    }

    private func connectionCheckFailureMessage(_ result: CommandResult) -> String {
        let fallback = "连接检查失败。请检查网络，并核对 App ID、App Secret 和飞书应用状态。"
        guard let data = result.output.data(using: .utf8),
              let payload = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let checks = payload["checks"] as? [[String: Any]] else {
            return fallback
        }

        func unsuccessfulCheck(_ name: String) -> [String: Any]? {
            checks.first { check in
                guard check["name"] as? String == name else { return false }
                return (check["status"] as? String)?.lowercased() != "pass"
            }
        }

        if unsuccessfulCheck("config_file") != nil
            || unsuccessfulCheck("app_resolved") != nil {
            return "没有找到可用的本机连接。请重新输入 App ID 和 App Secret。"
        }
        if unsuccessfulCheck("endpoint_open") != nil {
            return "无法连接飞书服务。请检查当前网络后重新检查。"
        }
        if let botCheck = unsuccessfulCheck("bot_identity") {
            let diagnostic = [botCheck["message"], botCheck["hint"]]
                .compactMap { $0 as? String }
                .joined(separator: " ")
                .lowercased()
            let networkMarkers = [
                "eof", "timeout", "timed out", "network", "connection",
                "dial tcp", "lookup ", "no such host", "tls",
            ]
            if networkMarkers.contains(where: diagnostic.contains) {
                return "无法连接飞书身份服务。请检查网络后重新检查；如果持续失败，再核对 App ID 和 App Secret。"
            }
            return "Bot 身份验证失败。请核对 App ID 和 App Secret。"
        }
        return fallback
    }

    func openDeveloperConsole() {
        if let url = URL(string: "https://open.feishu.cn/app") {
            NSWorkspace.shared.open(url)
        }
    }

    func discoverFirstUser() {
        guard !isDiscoveringUser else { return }
        let profile = setupProfile.trimmingCharacters(in: .whitespacesAndNewlines)
        guard setupPassed, !profile.isEmpty else {
            presentError(title: "暂不能添加用户", message: "请先保存并通过飞书连接检查。")
            return
        }
        isDiscoveringUser = true
        discoveredOpenID = ""
        let challenge = String(format: "%06d", Int.random(in: 0...999_999))
        userDiscoveryResult = "请在两分钟内用需要添加的飞书账号单聊机器人，并发送验证码：\(challenge)"
        let controller = bridge
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let result = controller.discoverFeishuUser(profile, challenge: challenge)
            Task { @MainActor in
                guard let self else { return }
                self.isDiscoveringUser = false
                if result.status == 0, result.output.hasPrefix("ou_") {
                    self.discoveredOpenID = result.output
                    self.userDiscoveryResult = "已找到飞书用户。下一步请选择他可以访问的 Codex 项目。"
                } else {
                    self.userDiscoveryResult = result.output.isEmpty
                        ? "没有收到验证码，请检查事件订阅后重试。"
                        : result.output
                }
            }
        }
    }

    func continueToUserAuthorization() {
        showConnectionSetup = false
        prepareConfiguration()
        if discoveredOpenID.hasPrefix("ou_")
            && !draftUsers.contains(where: { $0.openID == discoveredOpenID }) {
            let hasExistingUsers = draftUsers.contains { $0.openID.hasPrefix("ou_") }
            draftUsers.removeAll { !$0.openID.hasPrefix("ou_") }
            draftUsers.append(
                AuthorizedUserDraft(
                    name: hasExistingUsers ? "新用户" : "机主",
                    openID: discoveredOpenID,
                    projects: ""
                )
            )
        }
    }

    func prepareConfiguration() {
        let config = bridge.readConfig()
        availableProjects = bridge.codexProjectNames()
        pendingAccessRequests = bridge.pendingAccessRequests()
        draftProfile = String(describing: config["lark_profile"] ?? "codex-notify")
        draftUsers = configuredUsers(from: config)
        if draftUsers.isEmpty {
            draftUsers = [AuthorizedUserDraft()]
        }
        draftChats = (config["allowed_chat_ids"] as? [String] ?? []).joined(separator: ",")
        draftCurrentTaskEventKey = String(
            describing: config["current_task_menu_event_key"] ?? "current_task"
        )
        draftEventKey = String(describing: config["task_menu_event_key"] ?? "select_task")
        draftNewTaskEventKey = String(
            describing: config["new_task_menu_event_key"] ?? "new_task"
        )
        draftArchiveTaskEventKey = String(
            describing: config["archive_task_menu_event_key"] ?? "archive_task"
        )
        draftUsageEventKey = String(
            describing: config["usage_menu_event_key"] ?? "codex_usage"
        )
        draftDesktopSyncEventKey = String(
            describing: config["desktop_sync_menu_event_key"] ?? "sync_desktop"
        )
        draftDesktopSyncSwitchEventKey = String(
            describing: config["desktop_sync_switch_menu_event_key"] ?? "sync_desktop_switch"
        )
        draftTaskSubscriptionsEventKey = String(
            describing: config["task_subscriptions_menu_event_key"] ?? "task_subscriptions"
        )
        draftTaskSettingsEventKey = String(
            describing: config["task_settings_menu_event_key"] ?? "task_settings"
        )
        draftCompactContextEventKey = String(
            describing: config["compact_context_menu_event_key"] ?? "compact_task_context"
        )
        draftPromLightEventKey = String(
            describing: config["promlight_menu_event_key"] ?? "promlight"
        )
        draftPromLightLegendEventKey = String(
            describing: config["promlight_legend_menu_event_key"] ?? "promlight_legend"
        )
        draftMaxConcurrentRuns = min(
            8,
            max(1, (config["max_concurrent_runs"] as? NSNumber)?.intValue ?? 2)
        )
        showConfiguration = true
        refreshPromLightDevices()
    }

    func saveConfiguration() {
        let profile = draftProfile.trimmingCharacters(in: .whitespacesAndNewlines)
        let currentTaskEventKey = draftCurrentTaskEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let eventKey = draftEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let newTaskEventKey = draftNewTaskEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let archiveTaskEventKey = draftArchiveTaskEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let usageEventKey = draftUsageEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let desktopSyncEventKey = draftDesktopSyncEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let desktopSyncSwitchEventKey = draftDesktopSyncSwitchEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let taskSubscriptionsEventKey = draftTaskSubscriptionsEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let taskSettingsEventKey = draftTaskSettingsEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let compactContextEventKey = draftCompactContextEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let promLightEventKey = draftPromLightEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let promLightLegendEventKey = draftPromLightLegendEventKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !profile.isEmpty else {
            presentError(title: "配置未保存", message: "lark-cli Profile 不能为空。")
            return
        }
        let users = draftUsers.enumerated().map { index, user in
            (
                name: user.name.trimmingCharacters(in: .whitespacesAndNewlines),
                openID: user.openID.trimmingCharacters(in: .whitespacesAndNewlines),
                desktopFirst: user.desktopFirst,
                projects: user.projects
                    .split(whereSeparator: { $0 == "," || $0 == "，" })
                    .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                    .filter { !$0.isEmpty },
                index: index
            )
        }
        guard !users.isEmpty else {
            presentError(title: "配置未保存", message: "至少需要保留一个授权用户。")
            return
        }
        if let invalidUser = users.first(where: { !$0.openID.hasPrefix("ou_") }) {
            presentError(
                title: "配置未保存",
                message: "第 \(invalidUser.index + 1) 个用户的 open_id 必须以 ou_ 开头。"
            )
            return
        }
        let openIDs = users.map(\.openID)
        guard Set(openIDs).count == openIDs.count else {
            presentError(title: "配置未保存", message: "用户 open_id 不能重复。")
            return
        }
        if let emptyProjects = users.first(where: { $0.projects.isEmpty }) {
            presentError(
                title: "配置未保存",
                message: "第 \(emptyProjects.index + 1) 个用户至少需要一个允许项目；全部项目请填写 *。"
            )
            return
        }
        saveConfiguration(
            profile: profile,
            users: users,
            currentTaskEventKey: currentTaskEventKey,
            eventKey: eventKey,
            newTaskEventKey: newTaskEventKey,
            archiveTaskEventKey: archiveTaskEventKey,
            usageEventKey: usageEventKey,
            desktopSyncEventKey: desktopSyncEventKey,
            desktopSyncSwitchEventKey: desktopSyncSwitchEventKey,
            taskSubscriptionsEventKey: taskSubscriptionsEventKey,
            taskSettingsEventKey: taskSettingsEventKey,
            compactContextEventKey: compactContextEventKey,
            promLightEventKey: promLightEventKey,
            promLightLegendEventKey: promLightLegendEventKey
        )
    }

    private func saveConfiguration(
        profile: String,
        users: [(name: String, openID: String, desktopFirst: Bool, projects: [String], index: Int)],
        currentTaskEventKey: String,
        eventKey: String,
        newTaskEventKey: String,
        archiveTaskEventKey: String,
        usageEventKey: String,
        desktopSyncEventKey: String,
        desktopSyncSwitchEventKey: String,
        taskSubscriptionsEventKey: String,
        taskSettingsEventKey: String,
        compactContextEventKey: String,
        promLightEventKey: String,
        promLightLegendEventKey: String
    ) {
        let menuEventKeys = [
            currentTaskEventKey,
            eventKey,
            newTaskEventKey,
            archiveTaskEventKey,
            usageEventKey,
            desktopSyncEventKey,
            desktopSyncSwitchEventKey,
            taskSubscriptionsEventKey,
            taskSettingsEventKey,
            compactContextEventKey,
            promLightEventKey,
            promLightLegendEventKey,
        ]
        guard menuEventKeys.allSatisfy({ !$0.isEmpty }) else {
            presentError(title: "配置未保存", message: "十二个机器人菜单 Event Key 都不能为空。")
            return
        }
        guard Set(menuEventKeys).count == menuEventKeys.count else {
            presentError(title: "配置未保存", message: "十二个机器人菜单 Event Key 不能重复。")
            return
        }

        var config = bridge.readConfig()
        let previous = configuredUsers(from: config)
        let desktopFirstChanged = users.contains { user in
            let saved = previous.first { $0.openID == user.openID }
            return (saved?.desktopFirst ?? false) != user.desktopFirst
        }
        config["lark_profile"] = profile
        config["allowed_users"] = users.map { user in
            [
                "name": user.name.isEmpty ? "用户 \(user.index + 1)" : user.name,
                "open_id": user.openID,
                "allowed_projects": user.projects,
                "desktop_first": user.desktopFirst,
            ] as [String: Any]
        }
        config["allowed_sender_id"] = users[0].openID
        config["allowed_chat_ids"] = draftChats
            .split(separator: ",")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        config["current_task_menu_event_key"] = currentTaskEventKey
        config["task_menu_event_key"] = eventKey
        config["new_task_menu_event_key"] = newTaskEventKey
        config["archive_task_menu_event_key"] = archiveTaskEventKey
        config["usage_menu_event_key"] = usageEventKey
        config["desktop_sync_menu_event_key"] = desktopSyncEventKey
        config["desktop_sync_switch_menu_event_key"] = desktopSyncSwitchEventKey
        config["task_subscriptions_menu_event_key"] = taskSubscriptionsEventKey
        config["task_settings_menu_event_key"] = taskSettingsEventKey
        config["compact_context_menu_event_key"] = compactContextEventKey
        config["promlight_menu_event_key"] = promLightEventKey
        config["promlight_legend_menu_event_key"] = promLightLegendEventKey
        config["max_concurrent_runs"] = min(8, max(1, draftMaxConcurrentRuns))
        config["max_prompt_chars"] = config["max_prompt_chars"] ?? 12000
        config["max_reply_chars"] = config["max_reply_chars"] ?? 3000

        do {
            let wasRunning = bridge.isRunning()
            if wasRunning && desktopFirstChanged && !bridge.isUpdateInstallationSafe() {
                presentError(title: "配置未保存", message: "更改桌面优先会重启桥接。请等运行和排队的消息处理完后再保存。")
                return
            }
            try bridge.writeConfig(config)
            try bridge.removeAccessRequests(openIDs: Set(users.map(\.openID)))
            if wasRunning {
                let result = bridge.control("restart")
                if result.status != 0 {
                    presentError(title: "配置已保存，但重启失败", message: result.output)
                    refresh()
                    return
                }
            }
            showConfiguration = false
            refresh()
        } catch {
            presentError(title: "配置未保存", message: error.localizedDescription)
        }
    }

    func runDiagnosis() {
        let result = bridge.diagnose()
        diagnosisPassed = result.status == 0
        diagnosisText = result.output.isEmpty ? "诊断没有返回内容。" : result.output
        showDiagnosis = true
    }

    func installComponents() {
        health = bridge.healthSnapshot()
        guard health.activeRuns == 0,
              health.pendingInputs == 0,
              health.pendingDeliveries == 0,
              health.pendingTaskCreations == 0 else {
            presentError(
                title: "暂不能修复后台服务",
                message: "仍有运行中的 Task 或飞书工作等待处理。全部完成后再修复，现有消息不会被打断。"
            )
            return
        }
        let result = bridge.install()
        if result.status == 0 {
            alertTitle = "后台服务已修复"
            alertMessage = "原有配置和当前 Task 状态均已保留。"
        } else {
            presentError(title: "修复失败", message: result.output)
        }
        refresh()
    }

    func prepareUninstall() {
        health = bridge.healthSnapshot()
        guard health.pendingInputs == 0,
              health.pendingDeliveries == 0,
              health.pendingTaskCreations == 0 else {
            presentError(
                title: "暂不能卸载",
                message: "仍有排队消息、待补发结果或新建 Task 请求。全部处理完成后再卸载。"
            )
            return
        }
        let confirmation = NSAlert()
        confirmation.messageText = "移除后台桥接服务？"
        confirmation.informativeText = "后台服务和运行组件会被移除；飞书 Profile、授权配置、Task 状态和日志会保留，便于以后恢复。App 本身仍需由你移到废纸篓。"
        confirmation.alertStyle = .warning
        confirmation.addButton(withTitle: "移除服务并保留数据")
        confirmation.addButton(withTitle: "取消")
        guard confirmation.runModal() == .alertFirstButtonReturn else { return }
        let result = bridge.uninstallKeepingData()
        if result.status == 0 {
            alertTitle = "后台服务已移除"
            alertMessage = "本机配置和 Task 状态已保留。现在可以退出 App，并按需把 App 移到废纸篓。"
        } else {
            presentError(title: "卸载失败", message: result.output)
        }
        refresh()
    }

    func openLog() {
        let directory = bridge.logURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
        if !FileManager.default.fileExists(atPath: bridge.logURL.path) {
            FileManager.default.createFile(atPath: bridge.logURL.path, contents: nil)
        }
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: bridge.logURL.path)
        NSWorkspace.shared.open(bridge.logURL)
    }

    func openSupportDirectory() {
        NSWorkspace.shared.open(bridge.supportDirectory)
    }

    var hasConfiguredUsers: Bool {
        !configuredUsers(from: bridge.readConfig()).isEmpty
    }

    func addUser() {
        draftUsers.append(AuthorizedUserDraft())
    }

    func removeUser(id: UUID) {
        guard draftUsers.count > 1 else { return }
        draftUsers.removeAll { $0.id == id }
    }

    func prepareAccessRequest(_ request: AccessRequestDraft) {
        if !draftUsers.contains(where: { $0.openID == request.openID }) {
            draftUsers.append(
                AuthorizedUserDraft(
                    name: request.name,
                    openID: request.openID,
                    projects: ""
                )
            )
        }
    }

    func denyAccessRequest(_ request: AccessRequestDraft) {
        do {
            try bridge.removeAccessRequests(openIDs: [request.openID])
            pendingAccessRequests = bridge.pendingAccessRequests()
        } catch {
            presentError(title: "申请未处理", message: error.localizedDescription)
        }
    }

    private func configuredUsers(from config: [String: Any]) -> [AuthorizedUserDraft] {
        if let users = config["allowed_users"] as? [[String: Any]] {
            return users.compactMap { user in
                guard let openID = user["open_id"] as? String,
                      openID.hasPrefix("ou_"),
                      let projects = user["allowed_projects"] as? [String],
                      !projects.isEmpty else {
                    return nil
                }
                let preference = user["desktop_first"] as? NSNumber
                return AuthorizedUserDraft(
                    name: user["name"] as? String ?? "",
                    openID: openID,
                    projects: projects.joined(separator: ", "),
                    desktopFirst: preference.map { CFGetTypeID($0) == CFBooleanGetTypeID() && $0.boolValue } ?? false
                )
            }
        }
        let legacySender = String(describing: config["allowed_sender_id"] ?? "")
        return legacySender.hasPrefix("ou_")
            ? [AuthorizedUserDraft(name: "现有用户", openID: legacySender, projects: "*")]
            : []
    }

    private func presentError(title: String, message: String) {
        alertTitle = title
        alertMessage = message.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            ? "未知错误"
            : message
    }
}

private struct MainView: View {
    @ObservedObject var model: BridgeViewModel
    private let refreshTimer = Timer.publish(every: 2, on: .main, in: .common).autoconnect()

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 22) {
                header
                statusCard
                botCard
                healthCard
                usageCard
                promLightEntryCard
                HStack(alignment: .top, spacing: 16) {
                    connectionCard
                    actionsCard
                }
                Text("关闭此窗口不会关闭桥接。你可以从菜单栏图标再次打开控制中心。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .padding(28)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .frame(minWidth: 760, idealWidth: 820, minHeight: 760, idealHeight: 800)
        .background(Color(nsColor: .windowBackgroundColor))
        .sheet(isPresented: $model.showConfiguration) {
            ConfigurationView(model: model)
        }
        .sheet(isPresented: $model.showBotSetup) {
            BotSetupView(model: model)
        }
        .sheet(isPresented: $model.showConnectionSetup) {
            ConnectionSetupView(model: model)
        }
        .sheet(isPresented: $model.showDiagnosis) {
            DiagnosisView(model: model)
        }
        .sheet(isPresented: $model.showPromLightSettings) {
            PromLightManagementView(model: model)
        }
        .alert(
            model.alertTitle,
            isPresented: Binding(
                get: { model.alertMessage != nil },
                set: { if !$0 { model.alertMessage = nil } }
            )
        ) {
            Button("好", role: .cancel) {}
        } message: {
            Text(model.alertMessage ?? "")
        }
        .onAppear {
            model.refresh()
            model.refreshPromLightDevices()
        }
        .onReceive(refreshTimer) { _ in
            model.refresh()
        }
    }

    private var header: some View {
        HStack(spacing: 16) {
            Image(nsImage: NSApplication.shared.applicationIconImage)
                .resizable()
                .frame(width: 64, height: 64)
                .cornerRadius(14)
            VStack(alignment: .leading, spacing: 5) {
                Text(ProductBrand.name)
                    .font(.system(size: 26, weight: .semibold))
                Text("\(ProductBrand.tagline) · \(ProductBrand.edition)")
                    .font(.system(size: 14))
                    .foregroundStyle(.secondary)
            }
            Spacer()
            Text("v\(Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "")")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding(.top, 20)
    }

    private var statusCard: some View {
        let isStarting = model.isRunning && model.health.activeConsumers < 3
        return HStack(spacing: 16) {
            ZStack {
                Circle()
                    .fill(
                        isStarting
                            ? Color.orange.opacity(0.15)
                            : model.isRunning
                            ? Color.green.opacity(0.15)
                            : Color.secondary.opacity(0.12)
                    )
                    .frame(width: 52, height: 52)
                Image(
                    systemName: isStarting
                        ? "clock.fill"
                        : model.isRunning
                        ? "checkmark.circle.fill"
                        : "pause.circle.fill"
                )
                    .font(.system(size: 28))
                    .foregroundStyle(isStarting ? .orange : model.isRunning ? .green : .secondary)
            }
            VStack(alignment: .leading, spacing: 4) {
                Text(
                    isStarting
                        ? "\(ProductBrand.name) 正在启动"
                        : model.isRunning
                        ? "\(ProductBrand.name) 已开启"
                        : "\(ProductBrand.name) 已关闭"
                )
                    .font(.title3.weight(.semibold))
                Text(
                    isStarting
                        ? "登录后自动启动已开启 · 正在连接飞书 \(model.health.activeConsumers)/3"
                        : model.isRunning
                        ? "\(model.loginAutostartEnabled ? "登录后自动启动已开启" : "仅本次运行") · 事件监听 \(model.health.activeConsumers)/3"
                        : model.loginAutostartEnabled
                        ? "飞书消息当前不会进入 Codex · 下次登录会自动启动"
                        : "飞书消息不会进入 Codex · 登录后自动启动已关闭"
                )
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
            Spacer()
            Button {
                model.toggleBridge()
            } label: {
                Text(model.isRunning ? "停止本次运行…" : "立即开启")
                    .frame(minWidth: 90)
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            .fixedSize(horizontal: true, vertical: false)
            .tint(model.isRunning ? .red : .accentColor)
        }
        .padding(18)
        .background(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .fill(Color(nsColor: .controlBackgroundColor))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .stroke(Color.primary.opacity(0.08), lineWidth: 1)
        )
    }

    private var healthCard: some View {
        GroupBox("运行看板") {
            HStack(spacing: 0) {
                metric("事件消费者", "\(model.health.activeConsumers)/3", "dot.radiowaves.left.and.right")
                Divider().frame(height: 46)
                metric("运行 Task", "\(model.health.activeRuns)/\(model.health.maxConcurrentRuns)", "play.circle")
                Divider().frame(height: 46)
                metric("排队消息", "\(model.health.pendingInputs)", "text.line.first.and.arrowtriangle.forward")
                Divider().frame(height: 46)
                metric("待补发", "\(model.health.pendingDeliveries)", "arrow.clockwise")
                Divider().frame(height: 46)
                metric("最近飞书事件", lastEventText, "clock")
            }
            .padding(.vertical, 6)
        }
    }

    private var botCard: some View {
        GroupBox("飞书 Bot") {
            HStack(spacing: 14) {
                ZStack {
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                        .fill((model.setupPassed ? Color.green : Color.accentColor).opacity(0.12))
                        .frame(width: 44, height: 44)
                    Image(systemName: model.setupPassed ? "checkmark.message.fill" : "message.badge.fill")
                        .font(.system(size: 21))
                        .foregroundStyle(model.setupPassed ? Color.green : Color.accentColor)
                }
                VStack(alignment: .leading, spacing: 3) {
                    Text(model.setupPassed ? "飞书 Bot 已连接" : "先添加飞书 Bot")
                        .font(.headline)
                    Text(botConnectionSummary)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button(model.setupPassed ? "管理 Bot" : "添加 Bot") {
                    model.prepareBotSetup()
                }
                .buttonStyle(.borderedProminent)
            }
            .padding(.vertical, 5)
        }
    }

    private var botConnectionSummary: String {
        if model.isConfiguringProfile {
            return "正在检查当前连接…"
        }
        if model.setupPassed {
            return "Profile：\(model.profileName) · Bot 身份与飞书网络正常"
        }
        if model.botConnectionChecked {
            return "完成 Bot 连接后，再运行首次连接向导"
        }
        return "App Secret 只由这台 Mac 的钥匙串安全保存"
    }

    private var usageCard: some View {
        GroupBox("Codex 用量") {
            if model.health.codexUsage.isEmpty {
                HStack(spacing: 8) {
                    Image(systemName: "gauge.with.dots.needle.0percent")
                        .foregroundStyle(.secondary)
                    Text("暂无额度数据；桥接连接 Codex 后会自动刷新。")
                        .foregroundStyle(.secondary)
                    Spacer()
                }
                .padding(.vertical, 6)
            } else {
                VStack(spacing: 10) {
                    ForEach(model.health.codexUsage) { item in
                        HStack(spacing: 12) {
                            Text("\(item.name) · \(item.windowLabel)")
                                .frame(width: 190, alignment: .leading)
                                .lineLimit(1)
                            ProgressView(value: Double(item.remainingPercent), total: 100)
                            Text("剩余 \(item.remainingPercent)%")
                                .font(.headline.monospacedDigit())
                                .foregroundStyle(usageColor(item.remainingPercent))
                                .frame(width: 82, alignment: .trailing)
                            Text(resetText(item.resetsAt))
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .frame(width: 118, alignment: .trailing)
                        }
                    }
                }
                .padding(.vertical, 6)
            }
        }
    }

    private func usageColor(_ remaining: Int) -> Color {
        remaining <= 10 ? .red : remaining <= 30 ? .orange : .green
    }

    private func resetText(_ date: Date?) -> String {
        guard let date else { return "重置时间未知" }
        return date.formatted(
            Date.FormatStyle(date: .numeric, time: .shortened)
        ) + " 重置"
    }

    private var lastEventText: String {
        guard let date = model.health.lastFeishuEventAt else { return "暂无" }
        return date.formatted(date: .omitted, time: .shortened)
    }

    private func metric(_ title: String, _ value: String, _ icon: String) -> some View {
        VStack(spacing: 5) {
            Image(systemName: icon).foregroundStyle(.secondary)
            Text(value).font(.headline.monospacedDigit())
            Text(title).font(.caption).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity)
    }

    private var promLightEntryCard: some View {
        GroupBox("提示灯") {
            Button {
                model.showPromLightSettings = true
                model.refreshPromLightDevices()
            } label: {
                HStack(spacing: 14) {
                    ZStack {
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .fill(Color.accentColor.opacity(0.12))
                            .frame(width: 44, height: 44)
                        Image(systemName: "lightbulb.led.fill")
                            .font(.system(size: 21))
                            .foregroundStyle(Color.accentColor)
                    }
                    VStack(alignment: .leading, spacing: 3) {
                        Text("管理提示灯")
                            .font(.headline)
                        Text(promLightSummary)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        Text(
                            "当前支持：\(PromLightCompatibility.hardware) · "
                                + "设备版本 \(PromLightCompatibility.verifiedDeviceVersion)"
                                + "（release \(PromLightCompatibility.verifiedReleaseNumber)）"
                        )
                        .font(.caption2)
                        .foregroundStyle(.tertiary)
                        Text("其他型号或版本暂未验证，可能无法启用")
                            .font(.caption2)
                            .foregroundStyle(.tertiary)
                    }
                    Spacer()
                    Text("设备与绑定")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                    Image(systemName: "chevron.right")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.tertiary)
                }
                .contentShape(Rectangle())
                .padding(.vertical, 5)
            }
            .buttonStyle(.plain)
        }
    }

    private var promLightSummary: String {
        if model.isRefreshingPromLight {
            return "正在读取这台 Mac 上的 PromLight…"
        }
        let online = model.promLightDevices.count
        let bound = model.promLightBindingCount
        if online == 0 {
            return "未发现在线设备 · Bridge 已内置 PromLight Helper"
        }
        return "\(online) 盏在线 · \(bound) 盏已绑定 · 关联 Task 在飞书中管理"
    }

    private var connectionCard: some View {
        GroupBox("连接信息") {
            VStack(spacing: 12) {
                infoRow(icon: "person.crop.circle", title: "lark-cli Profile", value: model.profileName)
                Divider()
                infoRow(icon: "person.2", title: "授权用户", value: "\(model.authorizedUserCount) 位")
                Divider()
                infoRow(
                    icon: "person.badge.clock",
                    title: "待审批申请",
                    value: "\(model.pendingAccessRequests.count) 条"
                )
                Divider()
                infoRow(
                    icon: "dot.radiowaves.left.and.right",
                    title: "飞书事件",
                    value: "\(model.health.activeConsumers)/3 正常"
                )
                Divider()
                infoRow(icon: "sidebar.left", title: "Task 来源", value: "Codex Desktop 左侧栏")
            }
            .padding(.top, 6)
        }
        .frame(maxWidth: .infinity)
    }

    private var actionsCard: some View {
        GroupBox("管理") {
            VStack(spacing: 10) {
                actionButton("首次连接向导", icon: "link.badge.plus") {
                    model.prepareConnectionSetup()
                }
                actionButton("配置桥接", icon: "gearshape") { model.prepareConfiguration() }
                actionButton("运行诊断", icon: "stethoscope") { model.runDiagnosis() }
                Divider()
                loginAutostartSection
                Divider()
                appUpdateSection
                Divider()
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: 10) {
                        HStack(spacing: 8) {
                            Button {
                                model.openLog()
                            } label: {
                                Label("打开日志", systemImage: "doc.text")
                            }
                            Button {
                                model.openSupportDirectory()
                            } label: {
                                Label("数据目录", systemImage: "folder")
                            }
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                        Divider()
                        Text("修复使用当前 App 内置的组件，不访问 GitHub；原有配置和 Task 状态会保留。")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        actionButton("修复后台服务", icon: "wrench.and.screwdriver") {
                            model.installComponents()
                        }
                        Divider()
                        Button("移除后台服务…", role: .destructive) {
                            model.prepareUninstall()
                        }
                        .buttonStyle(.plain)
                    }
                    .padding(.top, 8)
                } label: {
                    Label("高级维护", systemImage: "gearshape.2")
                }
            }
            .padding(.top, 6)
        }
        .frame(maxWidth: .infinity)
    }

    private var loginAutostartSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                Label("登录后自动启动", systemImage: "power.circle")
                Spacer(minLength: 8)
                Toggle(
                    "登录后自动启动桥接",
                    isOn: Binding(
                        get: { model.loginAutostartEnabled },
                        set: { model.setLoginAutostartEnabled($0) }
                    )
                )
                .labelsHidden()
                .toggleStyle(.switch)
            }
            Text("只影响下次登录；不会自动弹出 App 窗口，也不会改变当前运行状态。")
                .font(.caption)
                .foregroundStyle(.secondary)
                .padding(.leading, 28)
        }
    }

    private var appUpdateSection: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                Label("App 更新", systemImage: "arrow.down.app")
                Spacer(minLength: 8)
                Text(
                    "v\(Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "")"
                )
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Button("检查更新") {
                    model.checkForUpdates()
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .fixedSize()
            }

            Divider()
                .padding(.leading, 28)

            HStack(spacing: 10) {
                Label("自动安装更新", systemImage: "arrow.triangle.2.circlepath")
                Spacer(minLength: 8)
                Toggle(
                    "自动安装 App 更新",
                    isOn: Binding(
                        get: { model.automaticUpdatesEnabled },
                        set: { model.setAutomaticUpdatesEnabled($0) }
                    )
                )
                .labelsHidden()
                .toggleStyle(.switch)
            }

            Text("启动或新的飞书事件触发检查，不定时轮询；桥接空闲时安装。")
                .font(.caption)
                .foregroundStyle(.secondary)
                .padding(.leading, 28)

            Label(
                "更新源：签名的 GitHub appcast；无法访问时请连接 VPN。",
                systemImage: "network"
            )
            .font(.caption)
            .foregroundStyle(.secondary)
            .padding(.leading, 28)
        }
        .padding(.vertical, 2)
    }

    private func infoRow(icon: String, title: String, value: String) -> some View {
        HStack(spacing: 10) {
            Image(systemName: icon)
                .foregroundStyle(.secondary)
                .frame(width: 20)
            Text(title)
            Spacer()
            Text(value)
                .foregroundStyle(.secondary)
                .lineLimit(1)
        }
    }

    private func actionButton(_ title: String, icon: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack {
                Image(systemName: icon)
                    .frame(width: 18)
                Text(title)
                Spacer()
                Image(systemName: "chevron.right")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .padding(.vertical, 5)
    }
}

private struct BotSetupView: View {
    @ObservedObject var model: BridgeViewModel
    @State private var showAdvancedSettings = false

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 14) {
                Image(systemName: "message.badge.fill")
                    .font(.system(size: 30))
                    .foregroundStyle(Color.accentColor)
                VStack(alignment: .leading, spacing: 3) {
                    Text("添加飞书 Bot")
                        .font(.title2.weight(.semibold))
                    Text("先建立并验证 Bot 连接，再进入首次连接向导。")
                        .foregroundStyle(.secondary)
                }
                Spacer()
            }
            .padding(24)

            Divider()

            VStack(alignment: .leading, spacing: 18) {
                if model.setupUsesExistingProfile {
                    existingConnection
                } else {
                    credentialForm
                }

                statusBox
                Spacer()
            }
            .padding(24)

            Divider()

            HStack {
                Button("取消") { model.dismissBotSetup() }
                    .keyboardShortcut(.cancelAction)
                    .disabled(model.isConfiguringProfile)
                Spacer()
                Button(model.botSetupPrimaryTitle) { model.completeBotSetup() }
                    .buttonStyle(.borderedProminent)
                    .disabled(!model.setupPassed || model.isConfiguringProfile)
            }
            .padding(.horizontal, 24)
            .padding(.vertical, 16)
        }
        .frame(width: 660, height: 560)
        .interactiveDismissDisabled(model.isConfiguringProfile)
    }

    private var existingConnection: some View {
        VStack(alignment: .leading, spacing: 14) {
            Label(
                model.isConfiguringProfile
                    ? "正在检查当前 Bot"
                    : (model.setupPassed ? "当前 Bot 已连接" : "当前 Bot 需要检查"),
                systemImage: model.isConfiguringProfile
                    ? "clock"
                    : (model.setupPassed ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
            )
                .font(.headline)
                .foregroundStyle(
                    model.isConfiguringProfile
                        ? Color.secondary
                        : (model.setupPassed ? Color.green : Color.orange)
                )
            Text("本机连接名称：\(model.setupProfile)")
                .font(.callout)
                .foregroundStyle(.secondary)
            HStack(spacing: 12) {
                Button(model.isConfiguringProfile ? "正在检查…" : "重新检查") {
                    model.recheckProfile()
                }
                .disabled(model.isConfiguringProfile)
                Button("重新配置凭据") {
                    model.startCredentialReconfiguration()
                }
                .disabled(model.isConfiguringProfile)
            }
            .buttonStyle(.bordered)
        }
    }

    private var credentialForm: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                VStack(alignment: .leading, spacing: 3) {
                    Text("连接企业自建应用")
                        .font(.headline)
                    Text("还没有应用时，先去飞书开放平台创建。")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button("打开飞书开放平台", systemImage: "arrow.up.right.square") {
                    model.openDeveloperConsole()
                }
                .buttonStyle(.link)
            }

            VStack(alignment: .leading, spacing: 6) {
                Text("App ID")
                    .font(.callout.weight(.medium))
                TextField("cli_…", text: $model.setupAppID)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(.body, design: .monospaced))
            }

            VStack(alignment: .leading, spacing: 6) {
                Text("App Secret")
                    .font(.callout.weight(.medium))
                SecureField("请输入 App Secret", text: $model.setupAppSecret)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(.body, design: .monospaced))
                Label("Secret 通过 stdin 写入 macOS 钥匙串，不进入配置文件或日志", systemImage: "lock.fill")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            DisclosureGroup("高级设置", isExpanded: $showAdvancedSettings) {
                VStack(alignment: .leading, spacing: 6) {
                    Text("本机连接名称")
                        .font(.callout.weight(.medium))
                    TextField("codex-notify", text: $model.setupProfile)
                        .textFieldStyle(.roundedBorder)
                    Text("通常无需修改；仅用于在这台 Mac 上区分多个飞书应用。")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                .padding(.top, 8)
            }

            HStack {
                Spacer()
                Button(model.isConfiguringProfile ? "正在检查…" : "保存并检查 Bot") {
                    model.configureProfileAndCheck()
                }
                .buttonStyle(.borderedProminent)
                .disabled(model.isConfiguringProfile)
            }
        }
    }

    private var statusBox: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: model.setupPassed ? "checkmark.circle.fill" : "info.circle")
                .foregroundStyle(model.setupPassed ? Color.green : Color.secondary)
            Text(model.setupResult.isEmpty ? "等待添加飞书 Bot。" : model.setupResult)
                .font(.callout)
                .foregroundStyle(.secondary)
                .textSelection(.enabled)
            Spacer()
        }
        .padding(12)
        .background(Color(nsColor: .controlBackgroundColor).opacity(0.65))
        .clipShape(RoundedRectangle(cornerRadius: 10))
    }
}

private enum ConnectionSetupPath {
    case choice
    case codex
    case manual
}

private struct ConnectionSetupView: View {
    @ObservedObject var model: BridgeViewModel
    @State private var setupPath = ConnectionSetupPath.choice
    @State private var currentStep = 1
    @State private var showConfigurationChecklist = false
    @State private var confirmedSteps = Set<Int>()
    @State private var codexPromptCopied = false

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            if setupPath == .manual {
                progressBar
                    .padding(.horizontal, 34)
                    .padding(.vertical, 22)
                workspace
                    .padding(.horizontal, 28)
                    .padding(.bottom, 22)
            } else {
                setupPathWorkspace
                    .padding(28)
            }
            Divider()
            if setupPath == .manual {
                footer
            } else {
                setupPathFooter
            }
        }
        .frame(
            minWidth: 820,
            idealWidth: 1120,
            minHeight: 620,
            idealHeight: 760
        )
        .background(Color(nsColor: .windowBackgroundColor))
        .sheet(isPresented: $showConfigurationChecklist) {
            ConfigurationChecklistView(model: model)
        }
    }

    @ViewBuilder
    private var setupPathWorkspace: some View {
        switch setupPath {
        case .choice:
            VStack(alignment: .leading, spacing: 24) {
                sectionHeader(
                    "选择配置方式",
                    "飞书 Bot 已连接。接下来可以让 Codex 协助完成大部分设置，也可以按向导自己操作。"
                )
                HStack(spacing: 20) {
                    setupPathCard(
                        icon: "sparkles",
                        title: "让 Codex 帮我配置",
                        detail: "安装本地配置 Skill，复制一段指令到你自己的 Codex Task。Codex 会尽可能自动操作，只在必要时请你确认。",
                        note: "推荐 · 无需额外安装",
                        buttonTitle: "使用 Codex 配置"
                    ) {
                        if model.prepareCodexAssistedSetup() {
                            setupPath = .codex
                        }
                    }
                    setupPathCard(
                        icon: "hand.tap",
                        title: "我自己手动配置",
                        detail: "按照两步向导配置机器人，并添加可以使用的飞书账号和 Codex 项目权限。",
                        note: "适合希望逐项核对的用户",
                        buttonTitle: "使用手动向导"
                    ) {
                        setupPath = .manual
                    }
                }
                Spacer()
                Label(
                    "App Secret 已由 DeepOri Bridge 安全存入 macOS 钥匙串，不会发送给 Codex。",
                    systemImage: "lock.shield.fill"
                )
                    .font(.callout)
                    .foregroundStyle(.secondary)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)

        case .codex:
            HStack(spacing: 0) {
                ScrollView {
                    VStack(alignment: .leading, spacing: 18) {
                        sectionHeader(
                            "把这段指令发给你的 Codex",
                            "配置助手已经安装到本机。打开任意 Codex Task，粘贴并发送下面的指令。"
                        )
                        Text(ProductBrand.codexSetupPrompt)
                            .font(.system(.callout, design: .monospaced))
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(16)
                            .background(Color(nsColor: .textBackgroundColor))
                            .clipShape(RoundedRectangle(cornerRadius: 10))
                            .overlay {
                                RoundedRectangle(cornerRadius: 10)
                                    .stroke(Color.primary.opacity(0.10), lineWidth: 1)
                            }
                    }
                    .padding(30)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)

                Divider()

                VStack(alignment: .leading, spacing: 18) {
                    sidePanelHeader(
                        icon: model.codexSetupSkillReady
                            ? "checkmark.circle.fill"
                            : "exclamationmark.triangle",
                        title: model.codexSetupSkillReady
                            ? "Codex 配置助手已就绪"
                            : "配置助手未就绪",
                        detail: model.codexSetupStatus
                    )
                    Divider()
                    VStack(alignment: .leading, spacing: 10) {
                        Label("Codex 会自动完成可安全自动化的步骤", systemImage: "checkmark.circle")
                        Label("登录、发布和项目权限仍需你确认", systemImage: "person.crop.circle.badge.checkmark")
                        Label("不需要安装飞书插件", systemImage: "puzzlepiece.extension")
                    }
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    Spacer()
                    Button(codexPromptCopied ? "已复制，可在 Codex 粘贴" : "复制指令并打开 Codex") {
                        codexPromptCopied = model.copyCodexSetupPrompt(openCodex: true)
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.large)
                    Button("仅复制指令") {
                        codexPromptCopied = model.copyCodexSetupPrompt(openCodex: false)
                    }
                }
                .frame(width: 330)
                .frame(maxHeight: .infinity, alignment: .topLeading)
                .padding(28)
            }
            .background(Color(nsColor: .controlBackgroundColor).opacity(0.34))
            .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 16, style: .continuous)
                    .stroke(Color.primary.opacity(0.10), lineWidth: 1)
            }

        case .manual:
            EmptyView()
        }
    }

    private func setupPathCard(
        icon: String,
        title: String,
        detail: String,
        note: String,
        buttonTitle: String,
        action: @escaping () -> Void
    ) -> some View {
        VStack(alignment: .leading, spacing: 16) {
            Image(systemName: icon)
                .font(.system(size: 34, weight: .medium))
                .foregroundStyle(Color.accentColor)
            Text(title)
                .font(.title2.weight(.semibold))
            Text(detail)
                .font(.body)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Text(note)
                .font(.caption.weight(.medium))
                .foregroundStyle(Color.accentColor)
            Button(action: action) {
                HStack {
                    Text(buttonTitle)
                        .font(.callout.weight(.semibold))
                    Spacer()
                    Image(systemName: "arrow.right.circle.fill")
                }
            }
            .buttonStyle(.bordered)
            .controlSize(.large)
        }
        .padding(24)
        .frame(maxWidth: .infinity, alignment: .topLeading)
        .background(Color(nsColor: .controlBackgroundColor).opacity(0.55))
        .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(Color.primary.opacity(0.10), lineWidth: 1)
        }
    }

    private var setupPathFooter: some View {
        HStack {
            if setupPath == .codex {
                Button("返回选择") {
                    setupPath = .choice
                }
                Spacer()
                Text("Codex 自动配置")
                    .font(.callout)
                    .foregroundStyle(.secondary)
                Spacer()
                Button("改用手动配置") { setupPath = .manual }
                    .buttonStyle(.bordered)
            } else {
                Button("稍后设置") {
                    model.showConnectionSetup = false
                }
                Spacer()
            }
        }
        .padding(.horizontal, 28)
        .padding(.vertical, 16)
    }

    private var header: some View {
        HStack(spacing: 14) {
            Image(nsImage: NSApp.applicationIconImage)
                .resizable()
                .scaledToFit()
                .frame(width: 48, height: 48)
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 8) {
                    Text(ProductBrand.name)
                        .font(.title3.weight(.semibold))
                    Text(ProductBrand.edition)
                        .font(.caption.weight(.medium))
                        .foregroundStyle(Color.accentColor)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(Color.accentColor.opacity(0.10))
                        .clipShape(Capsule())
                    Text(ProductBrand.systemRequirement)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Text("\(ProductBrand.purpose) · \(ProductBrand.localPromise)")
                    .font(.callout)
                    .foregroundStyle(.secondary)
            }
            Spacer()
            Button {
                model.showConnectionSetup = false
            } label: {
                Image(systemName: "xmark.circle.fill")
                    .font(.system(size: 22, weight: .medium))
                    .symbolRenderingMode(.hierarchical)
                    .foregroundStyle(.secondary)
                    .padding(4)
                    .contentShape(Circle())
            }
            .buttonStyle(.plain)
            .focusable(false)
            .help("关闭向导")
            .accessibilityLabel("关闭向导")
        }
        .padding(.horizontal, 28)
        .padding(.vertical, 18)
    }

    private var progressBar: some View {
        HStack(spacing: 0) {
            ForEach(1...2, id: \.self) { step in
                progressStep(step)
                if step < 2 {
                    Rectangle()
                        .fill(step < currentStep ? Color.green.opacity(0.55) : Color.secondary.opacity(0.22))
                        .frame(height: 1)
                        .padding(.horizontal, 14)
                }
            }
        }
    }

    private func progressStep(_ step: Int) -> some View {
        let titles = ["配置机器人", "添加使用者"]
        let complete = step < currentStep
        let current = step == currentStep
        let available = step <= currentStep

        return Button {
            currentStep = step
        } label: {
            HStack(spacing: 10) {
                Image(systemName: complete ? "checkmark.circle.fill" : "\(step).circle")
                    .font(.system(size: 27, weight: .medium))
                    .foregroundStyle(complete ? Color.green : (current ? Color.accentColor : Color.secondary))
                VStack(alignment: .leading, spacing: 2) {
                    Text(titles[step - 1])
                        .font(.callout.weight(current ? .semibold : .medium))
                        .foregroundStyle(current ? Color.primary : Color.secondary)
                    Text(complete ? "已完成" : (current ? "进行中" : "待开始"))
                        .font(.caption)
                        .foregroundStyle(current ? Color.accentColor : Color.secondary)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!available)
    }

    private var workspace: some View {
        HStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    mainPanel
                }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(30)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)

            Divider()

            VStack(alignment: .leading, spacing: 18) {
                statusPanel
            }
                .frame(width: 330)
                .frame(maxHeight: .infinity, alignment: .topLeading)
                .padding(28)
        }
        .background(Color(nsColor: .controlBackgroundColor).opacity(0.34))
        .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(Color.primary.opacity(0.10), lineWidth: 1)
        }
    }

    @ViewBuilder
    private var mainPanel: some View {
        switch currentStep {
        case 1:
            sectionHeader(
                "现在去飞书完成 3 项设置",
                "这三项共同决定机器人能否收发消息、响应卡片和显示菜单。"
            )
            instructionRow(
                icon: "message.fill",
                title: "1. 开启机器人能力",
                detail: "在“添加应用能力”中添加机器人。"
            )
            Divider()
            instructionRow(
                icon: "bubble.left.and.bubble.right.fill",
                title: "2. 添加消息、卡片与菜单事件",
                detail: "按完整配置清单添加三个事件消费者和十二个菜单 Event Key。"
            )
            Divider()
            instructionRow(
                icon: "square.and.arrow.up.fill",
                title: "3. 创建并发布应用版本",
                detail: "发布后设置才会生效，菜单通常会在几分钟内刷新。"
            )
            Divider()
            HStack(spacing: 10) {
                Button("打开飞书开发者后台", systemImage: "arrow.up.right.square") {
                    model.openDeveloperConsole()
                }
                Button("查看完整配置清单", systemImage: "list.bullet.clipboard") {
                    showConfigurationChecklist = true
                }
            }
            .buttonStyle(.link)

        default:
            if model.hasConfiguredUsers {
                sectionHeader(
                    "选择谁可以使用",
                    "已有用户无需重新添加；需要添加其他人时，再用他的飞书账号完成验证码确认。"
                )
                instructionRow(
                    icon: "person.crop.circle.badge.checkmark",
                    title: "1. 已有用户可以继续使用",
                    detail: "如果不需要调整人员或项目权限，可以直接完成设置。"
                )
                Divider()
                instructionRow(
                    icon: "person.crop.circle.badge.plus",
                    title: "2. 需要时添加飞书用户",
                    detail: "点击右侧“添加飞书用户”，再用该账号向机器人发送屏幕显示的验证码。"
                )
                Divider()
                instructionRow(
                    icon: "folder.badge.gearshape",
                    title: "3. 管理用户与项目",
                    detail: "为每位用户选择可以访问的 Codex 项目，不会默认开放全部项目。"
                )
            } else {
                sectionHeader(
                    "添加第一个飞书用户",
                    "添加后，这个账号才能通过飞书使用 \(ProductBrand.name)。"
                )
                instructionRow(
                    icon: "person.crop.circle.badge.plus",
                    title: "1. 点击“添加飞书用户”",
                    detail: "\(ProductBrand.name) 会显示一个只使用一次的验证码。"
                )
                Divider()
                instructionRow(
                    icon: "ellipsis.message.fill",
                    title: "2. 在飞书发送验证码",
                    detail: "用需要添加的账号单聊机器人，并发送屏幕显示的验证码。"
                )
                Divider()
                instructionRow(
                    icon: "folder.badge.plus",
                    title: "3. 选择可访问项目",
                    detail: "添加成功后，为这个用户选择可以访问的 Codex 项目并保存。"
                )
            }
        }
    }

    @ViewBuilder
    private var statusPanel: some View {
        switch currentStep {
        case 1:
            sidePanelHeader(
                icon: consoleCheckPassed ? "checkmark.shield.fill" : "checkmark.shield",
                title: consoleCheckPassed ? "基础连接检查通过" : "完成后检查",
                detail: consoleCheckPassed
                    ? "\(ProductBrand.name) 已确认 Bot 身份和飞书网络可用。权限、事件与版本仍以开放平台显示为准。"
                    : "检查 Bot 身份和飞书网络，并保留一份清晰的人工核对边界。"
            )
            Spacer()
            Button(
                model.isConfiguringProfile
                    ? "正在检查…"
                    : (consoleCheckPassed ? "重新检查" : "我已完成，开始检查")
            ) {
                confirmedSteps.insert(1)
                model.recheckProfile()
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            .disabled(model.isConfiguringProfile)

        default:
            sidePanelHeader(
                icon: authorizationStatusIcon,
                title: authorizationStatusTitle,
                detail: authorizationStatusDetail
            )
            Spacer()
            Button(
                model.isDiscoveringUser
                    ? "正在等待飞书消息…"
                    : "添加飞书用户"
            ) {
                model.discoverFirstUser()
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            .disabled(!model.setupPassed || model.isDiscoveringUser)

            if model.hasConfiguredUsers && model.discoveredOpenID.isEmpty {
                Button("管理用户与项目") {
                    model.continueToUserAuthorization()
                }
                .buttonStyle(.bordered)
            }

            Text("添加成功后仍需选择可访问的 Codex 项目，不会默认开放全部项目。")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private var consoleCheckPassed: Bool {
        confirmedSteps.contains(1) && model.setupPassed && !model.isConfiguringProfile
    }

    private var authorizationStatusIcon: String {
        if !model.discoveredOpenID.isEmpty || model.hasConfiguredUsers {
            return "person.crop.circle.badge.checkmark"
        }
        return "person.badge.clock"
    }

    private var authorizationStatusTitle: String {
        if !model.discoveredOpenID.isEmpty {
            return "飞书用户已添加"
        }
        return model.hasConfiguredUsers ? "已有 \(model.authorizedUserCount) 位使用者" : "等待添加用户"
    }

    private var authorizationStatusDetail: String {
        if !model.userDiscoveryResult.isEmpty {
            return model.userDiscoveryResult
        }
        if model.hasConfiguredUsers {
            return "可以直接完成设置；需要添加其他人时，再点击“添加飞书用户”。"
        }
        return "点击“添加飞书用户”后，按这里显示的提示到飞书发送验证码。"
    }

    private var footer: some View {
        HStack {
            if currentStep > 1 {
                Button("返回") { currentStep -= 1 }
            } else {
                Button("稍后设置") { model.showConnectionSetup = false }
                    .keyboardShortcut(.cancelAction)
            }
            Spacer()
            Text("第 \(currentStep) 步，共 2 步")
                .font(.callout)
                .foregroundStyle(.secondary)
            Spacer()
            Button(primaryFooterTitle) { advance() }
                .buttonStyle(.borderedProminent)
                .disabled(!canAdvance)
                .frame(minWidth: 110)
        }
        .padding(.horizontal, 28)
        .padding(.vertical, 16)
    }

    private var primaryFooterTitle: String {
        if currentStep == 2 {
            return model.hasConfiguredUsers && model.discoveredOpenID.isEmpty
                ? "完成设置"
                : "设置可访问项目"
        }
        return "继续"
    }

    private var canAdvance: Bool {
        switch currentStep {
        case 1:
            return consoleCheckPassed
        case 2:
            return model.setupPassed
                && (model.hasConfiguredUsers || !model.discoveredOpenID.isEmpty)
        default:
            return false
        }
    }

    private func advance() {
        if currentStep == 2 {
            if model.hasConfiguredUsers && model.discoveredOpenID.isEmpty {
                model.showConnectionSetup = false
            } else {
                model.continueToUserAuthorization()
            }
        } else {
            currentStep += 1
        }
    }

    private func sectionHeader(_ title: String, _ subtitle: String) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title)
                .font(.title2.weight(.semibold))
            Text(subtitle)
                .font(.body)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(.bottom, 6)
    }

    private func sidePanelHeader(icon: String, title: String, detail: String) -> some View {
        VStack(alignment: .center, spacing: 16) {
            Image(systemName: icon)
                .font(.system(size: 52, weight: .light))
                .foregroundStyle(title.contains("通过") || title.contains("已") ? Color.green : Color.accentColor)
                .frame(height: 64)
            VStack(alignment: .leading, spacing: 4) {
                Text(title)
                    .font(.title3.weight(.semibold))
                    .frame(maxWidth: .infinity, alignment: .center)
                Text(detail)
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .lineLimit(6)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .frame(maxWidth: .infinity)
    }

    private func instructionRow(icon: String, title: String, detail: String) -> some View {
        HStack(alignment: .top, spacing: 14) {
            ZStack {
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(Color.accentColor.opacity(0.10))
                    .frame(width: 46, height: 46)
                Image(systemName: icon)
                    .font(.title3)
                    .foregroundStyle(Color.accentColor)
            }
            VStack(alignment: .leading, spacing: 4) {
                Text(title)
                    .font(.headline)
                Text(detail)
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(.vertical, 8)
    }

}

private struct ConfigurationChecklistView: View {
    @ObservedObject var model: BridgeViewModel
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                VStack(alignment: .leading, spacing: 4) {
                    Text("完整配置清单")
                        .font(.title2.weight(.semibold))
                    Text("在飞书开放平台逐项核对；完成后创建并发布应用版本。")
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button("完成") { dismiss() }
                    .keyboardShortcut(.defaultAction)
            }
            .padding(24)
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    checklistSection("机器人权限", items: [
                        "接收单聊消息、读取消息及消息资源",
                        "发送和更新消息、上传图片与文件（含 im:resource）",
                    ])
                    checklistSection("长连接事件与卡片回调", items: [
                        "im.message.receive_v1",
                        "application.bot.menu_v6",
                        "card.action.trigger",
                    ])
                    checklistSection("机器人菜单 Event Key", items: [
                        "一级菜单 · Task 管理",
                        "current_task · 当前 Task",
                        "select_task · 切换 Task",
                        "new_task · 新建 Task",
                        "archive_task · 归档当前 Task",
                        "一级菜单 · 桌面task",
                        "task_subscriptions · 订阅桌面 Task",
                        "sync_desktop · 接续当前 Task",
                        "sync_desktop_switch · 接续其他 Task",
                        "一级菜单 · 模型设置",
                        "task_settings · 修改当前 Task 模型",
                        "compact_task_context · 压缩当前 Task 上下文",
                        "codex_usage · Codex 额度用量",
                        "一级菜单 · 提示灯",
                        "promlight · 我的提示灯",
                        "promlight_legend · 灯光状态说明",
                    ])
                    Divider()
                    Button("打开飞书开放平台", systemImage: "arrow.up.right.square") {
                        model.openDeveloperConsole()
                    }
                    .buttonStyle(.borderedProminent)
                }
                .padding(24)
            }
        }
        .frame(width: 620, height: 560)
    }

    private func checklistSection(_ title: String, items: [String]) -> some View {
        GroupBox(title) {
            VStack(alignment: .leading, spacing: 9) {
                ForEach(items, id: \.self) { item in
                    Label(item, systemImage: "circle")
                        .font(.callout)
                        .textSelection(.enabled)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.top, 6)
        }
    }
}

private struct PromLightManagementView: View {
    @ObservedObject var model: BridgeViewModel

    var body: some View {
        VStack(spacing: 0) {
            HStack(alignment: .center, spacing: 16) {
                ZStack {
                    RoundedRectangle(cornerRadius: 12, style: .continuous)
                        .fill(Color.accentColor.opacity(0.12))
                        .frame(width: 48, height: 48)
                    Image(systemName: "lightbulb.led.fill")
                        .font(.system(size: 23))
                        .foregroundStyle(Color.accentColor)
                }
                VStack(alignment: .leading, spacing: 4) {
                    Text("提示灯管理")
                        .font(.title2.weight(.semibold))
                    Text("连接这台 Mac 上的 PromLight，并设置设备名称和归属用户。")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button("完成") {
                    model.showPromLightSettings = false
                }
                .keyboardShortcut(.cancelAction)
            }
            .padding(.horizontal, 24)
            .padding(.vertical, 18)

            Divider()

            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    GroupBox("设备状态") {
                        VStack(alignment: .leading, spacing: 10) {
                            HStack(alignment: .top, spacing: 12) {
                                VStack(alignment: .leading, spacing: 5) {
                                    Label(
                                        "当前适配：\(PromLightCompatibility.hardware) · 设备报告 \(PromLightCompatibility.verifiedDeviceVersion)（release \(PromLightCompatibility.verifiedReleaseNumber)）",
                                        systemImage: "checkmark.seal"
                                    )
                                    Text(relayDescription)
                                        .foregroundStyle(.secondary)
                                }
                                .font(.caption)
                                Spacer(minLength: 12)
                                Button(
                                    model.isRefreshingPromLight ? "刷新中…" : "刷新设备",
                                    systemImage: "arrow.clockwise"
                                ) {
                                    model.refreshPromLightDevices()
                                }
                                .disabled(model.isRefreshingPromLight)
                            }

                            HStack(spacing: 8) {
                                Circle()
                                    .fill(model.promLightDevices.isEmpty ? Color.secondary : Color.green)
                                    .frame(width: 8, height: 8)
                                Text(model.promLightStatus)
                                    .font(.callout)
                                    .foregroundStyle(.secondary)
                            }
                        }
                        .padding(.top, 6)
                    }

                    GroupBox("绑定设备") {
                        VStack(alignment: .leading, spacing: 12) {
                            Text("可绑定多盏灯并分别归属用户。每盏灯关联哪些 Task，继续在飞书“提示灯”卡片中管理。")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)

                            if model.promLightDevices.isEmpty {
                                Label(
                                    "请先在 macOS 系统蓝牙中连接 PromLight，然后刷新设备。",
                                    systemImage: "antenna.radiowaves.left.and.right.slash"
                                )
                                .font(.callout)
                                .foregroundStyle(.secondary)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(.vertical, 12)
                            } else {
                                Picker("在线提示灯", selection: $model.selectedPromLightRelayRef) {
                                    ForEach(model.promLightDevices) { device in
                                        Text(deviceLabel(device))
                                            .tag(device.relayRef)
                                    }
                                }
                                Picker("归属用户", selection: $model.selectedPromLightOwnerOpenID) {
                                    ForEach(model.promLightOwners) { user in
                                        Text(user.name.isEmpty ? "已授权用户" : user.name)
                                            .tag(user.openID)
                                    }
                                }
                                TextField("可选名称，例如：书桌提示灯", text: $model.promLightName)
                                    .textFieldStyle(.roundedBorder)

                                HStack(spacing: 12) {
                                    Button("绑定到选定用户") {
                                        model.bindSelectedPromLight()
                                    }
                                    .buttonStyle(.borderedProminent)
                                    .disabled(
                                        model.selectedPromLightRelayRef.isEmpty
                                            || model.selectedPromLightOwnerOpenID.isEmpty
                                    )
                                    Text("绑定后，可在飞书中设置默认灯、重命名、关联 Task 或解除绑定。")
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }
                            }

                            if model.promLightOwners.isEmpty {
                                Label(
                                    "尚未保存授权用户。请先返回首页，进入“配置桥接”添加用户和允许项目。",
                                    systemImage: "exclamationmark.triangle"
                                )
                                .font(.caption)
                                .foregroundStyle(.orange)
                            }
                        }
                        .padding(.top, 6)
                    }

                    Label(
                        "DeepOri Bridge 已内置 PromLight 本地驱动，无需另装 PromLight App。当前自动提醒仅支持 Mac 中继。",
                        systemImage: "info.circle"
                    )
                    .font(.caption)
                    .foregroundStyle(.secondary)
                }
                .padding(22)
            }
        }
        .frame(width: 700, height: 500)
        .onAppear {
            model.refreshPromLightDevices()
        }
    }

    private var relayDescription: String {
        if model.promLightRelayType == "built-in" {
            let version = model.promLightHelperVersion.isEmpty
                ? PromLightCompatibility.builtInHelperVersion
                : model.promLightHelperVersion
            return "Mac 中继：Bridge 内置 PromLight Helper \(version) · Universal BLE/HID；其他型号或版本尚未验证。"
        }
        if model.promLightRelayType == "legacy-http" {
            let version = model.promLightRelayAppVersion.isEmpty
                ? PromLightCompatibility.legacyRelayAppVersion
                : model.promLightRelayAppVersion
            return "Mac 中继：PromLight App \(version) · 兼容回退；重新安装 Bridge 可恢复内置 Helper。"
        }
        return "Mac 中继：未检测到内置 PromLight Helper；请重新安装当前版本 Bridge。"
    }

    private func deviceLabel(_ device: PromLightDeviceDraft) -> String {
        var details = [device.label]
        if device.product.localizedCaseInsensitiveCompare(device.label) != .orderedSame {
            details.append(device.product)
        }
        if !device.deviceVersion.isEmpty {
            details.append("版本 \(device.deviceVersion)")
        }
        if let releaseNumber = device.releaseNumber {
            details.append("release \(releaseNumber)")
        }
        if device.boundOwnerOpenID != nil {
            details.append("已绑定")
        }
        return details.joined(separator: " · ")
    }
}

private struct ConfigurationView: View {
    @ObservedObject var model: BridgeViewModel
    @State private var showAdvancedSettings = false

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    connectionSettings
                    advancedSettings
                    accessRequests
                    authorizedUsers
                    Text("项目名必须与 Codex Desktop 左侧栏完全一致。多个群 Chat ID 使用英文逗号分隔；留空时优先使用与 Bot 的单聊。")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .padding(22)
            }
            Divider()
            footer
        }
        .frame(width: 720, height: 560)
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 5) {
            Text("桥接配置")
                .font(.title2.weight(.semibold))
            Text("App Secret 由 lark-cli 和 macOS Keychain 管理，不会保存在这里。")
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 24)
        .padding(.vertical, 18)
    }

    private var connectionSettings: some View {
        GroupBox("连接设置") {
            VStack(alignment: .leading, spacing: 5) {
                configurationField(
                    "lark-cli Profile",
                    placeholder: "例如 codex-notify",
                    text: $model.draftProfile,
                    monospaced: true
                )
                configurationField(
                    "允许的群 Chat ID",
                    placeholder: "可选；多个 ID 使用英文逗号分隔",
                    text: $model.draftChats,
                    monospaced: true
                )
                Divider().padding(.vertical, 5)
                Stepper(
                    "最多同时运行 \(model.draftMaxConcurrentRuns) 个 Task",
                    value: $model.draftMaxConcurrentRuns,
                    in: 1...8
                )
                Text("不同 Task 可并行；同一 Task 始终按顺序执行。提高并发会增加内存和 CPU 占用。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .padding(.top, 6)
        }
    }

    private var advancedSettings: some View {
        GroupBox {
            DisclosureGroup("机器人菜单 Event Key", isExpanded: $showAdvancedSettings) {
                VStack(alignment: .leading, spacing: 10) {
                    configurationField(
                        "当前 Task",
                        placeholder: "current_task",
                        text: $model.draftCurrentTaskEventKey,
                        monospaced: true
                    )
                    configurationField(
                        "切换 Task",
                        placeholder: "select_task",
                        text: $model.draftEventKey,
                        monospaced: true
                    )
                    configurationField(
                        "新建 Task",
                        placeholder: "new_task",
                        text: $model.draftNewTaskEventKey,
                        monospaced: true
                    )
                    configurationField(
                        "归档当前 Task",
                        placeholder: "archive_task",
                        text: $model.draftArchiveTaskEventKey,
                        monospaced: true
                    )
                    configurationField(
                        "订阅桌面 Task",
                        placeholder: "task_subscriptions",
                        text: $model.draftTaskSubscriptionsEventKey,
                        monospaced: true
                    )
                    configurationField(
                        "接续当前 Task",
                        placeholder: "sync_desktop",
                        text: $model.draftDesktopSyncEventKey,
                        monospaced: true
                    )
                    configurationField(
                        "接续其他 Task",
                        placeholder: "sync_desktop_switch",
                        text: $model.draftDesktopSyncSwitchEventKey,
                        monospaced: true
                    )
                    configurationField(
                        "修改当前 Task 模型",
                        placeholder: "task_settings",
                        text: $model.draftTaskSettingsEventKey,
                        monospaced: true
                    )
                    configurationField(
                        "压缩当前 Task 上下文",
                        placeholder: "compact_task_context",
                        text: $model.draftCompactContextEventKey,
                        monospaced: true
                    )
                    configurationField(
                        "Codex 额度用量",
                        placeholder: "codex_usage",
                        text: $model.draftUsageEventKey,
                        monospaced: true
                    )
                    configurationField(
                        "我的提示灯",
                        placeholder: "promlight",
                        text: $model.draftPromLightEventKey,
                        monospaced: true
                    )
                    configurationField(
                        "灯光状态说明",
                        placeholder: "promlight_legend",
                        text: $model.draftPromLightLegendEventKey,
                        monospaced: true
                    )
                }
                .padding(.top, 10)
            }
            .padding(.vertical, 4)
        }
    }

    @ViewBuilder
    private var accessRequests: some View {
        if !model.pendingAccessRequests.isEmpty {
            GroupBox("待审批访问申请") {
                VStack(alignment: .leading, spacing: 10) {
                    ForEach(model.pendingAccessRequests) { request in
                        HStack(spacing: 10) {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(request.name.isEmpty ? "飞书用户" : request.name)
                                Text(request.openID)
                                    .font(.caption.monospaced())
                                    .foregroundStyle(.secondary)
                                    .textSelection(.enabled)
                            }
                            Spacer()
                            Button("拒绝", role: .destructive) {
                                model.denyAccessRequest(request)
                            }
                            Button("配置授权") {
                                model.prepareAccessRequest(request)
                            }
                            .buttonStyle(.borderedProminent)
                        }
                        .padding(10)
                        .background(Color.orange.opacity(0.08))
                        .clipShape(RoundedRectangle(cornerRadius: 8))
                    }
                    Text("配置授权后仍需填写明确项目并保存；留空不会获得权限。")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                .padding(.top, 6)
            }
        }
    }

    private var authorizedUsers: some View {
        GroupBox {
            VStack(spacing: 12) {
                ForEach($model.draftUsers) { $user in
                    VStack(alignment: .leading, spacing: 10) {
                        HStack {
                            Text(user.name.isEmpty ? "未命名用户" : user.name)
                                .font(.headline)
                            Spacer()
                            Button(role: .destructive) {
                                model.removeUser(id: user.id)
                            } label: {
                                Label("删除", systemImage: "trash")
                            }
                            .buttonStyle(.borderless)
                            .disabled(model.draftUsers.count == 1)
                            .help(
                                model.draftUsers.count == 1
                                    ? "至少保留一位授权用户"
                                    : "删除这位用户"
                            )
                        }
                        configurationField(
                            "备注名",
                            placeholder: "用于本机辨认，不会发送给 Codex",
                            text: $user.name
                        )
                        configurationField(
                            "用户 open_id",
                            placeholder: "ou_...",
                            text: $user.openID,
                            monospaced: true
                        )
                        .onChange(of: user.openID) { _ in user.desktopFirst = false }
                        configurationField(
                            "允许项目",
                            placeholder: "英文逗号分隔；* 表示全部项目",
                            text: $user.projects
                        )
                        if !model.availableProjects.isEmpty {
                            Menu("从 Codex 左侧栏选择") {
                                ForEach(model.availableProjects, id: \.self) { project in
                                    Button {
                                        toggleProject(project, projects: $user.projects)
                                    } label: {
                                        if selectedProjects(user.projects).contains(project) {
                                            Label(project, systemImage: "checkmark")
                                        } else {
                                            Text(project)
                                        }
                                    }
                                }
                            }
                            Text("已读取这台 Mac 的 Codex 项目；可多选。全部项目仍需手动输入 *，避免误授权。")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        Toggle("桌面优先", isOn: $user.desktopFirst)
                            .toggleStyle(.switch)
                        Text("这位用户发来纯文字时，优先在已运行的 Codex 桌面端打开原 Task，可能切换这台 Mac 上显示的对话。桌面未接手时，桥接仍会尝试后台处理。")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .padding(14)
                    .background(Color(nsColor: .controlBackgroundColor))
                    .clipShape(RoundedRectangle(cornerRadius: 10))
                    .overlay(
                        RoundedRectangle(cornerRadius: 10)
                            .stroke(Color.primary.opacity(0.08), lineWidth: 1)
                    )
                }
            }
            .padding(.top, 6)
        } label: {
            HStack {
                Text("授权用户")
                Spacer()
                Button("添加用户", systemImage: "plus") { model.addUser() }
            }
        }
    }

    private var footer: some View {
        HStack {
            Text("保存后，正在运行的桥接会自动重启并保留当前 Task。")
                .font(.caption)
                .foregroundStyle(.secondary)
            Spacer()
            Button("取消") { model.showConfiguration = false }
                .keyboardShortcut(.cancelAction)
            Button("保存") { model.saveConfiguration() }
                .buttonStyle(.borderedProminent)
                .keyboardShortcut(.defaultAction)
        }
        .padding(.horizontal, 24)
        .padding(.vertical, 14)
    }

    private func configurationField(
        _ title: String,
        placeholder: String,
        text: Binding<String>,
        monospaced: Bool = false
    ) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(title)
                .font(.caption.weight(.medium))
                .foregroundStyle(.secondary)
            TextField(placeholder, text: text)
                .textFieldStyle(.roundedBorder)
                .font(monospaced ? .system(.body, design: .monospaced) : .body)
        }
    }

    private func selectedProjects(_ value: String) -> Set<String> {
        Set(
            value
                .split(whereSeparator: { $0 == "," || $0 == "，" })
                .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                .filter { !$0.isEmpty }
        )
    }

    private func toggleProject(_ project: String, projects: Binding<String>) {
        var selected = selectedProjects(projects.wrappedValue)
        if selected.contains("*") {
            selected = [project]
        } else if selected.contains(project) {
            selected.remove(project)
        } else {
            selected.insert(project)
        }
        projects.wrappedValue = selected
            .sorted { $0.localizedStandardCompare($1) == .orderedAscending }
            .joined(separator: ", ")
    }
}

private struct DiagnosisView: View {
    @ObservedObject var model: BridgeViewModel

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 10) {
                Image(systemName: model.diagnosisPassed ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                    .foregroundStyle(model.diagnosisPassed ? .green : .orange)
                    .font(.title2)
                Text(model.diagnosisPassed ? "诊断通过" : "诊断发现问题")
                    .font(.title2.weight(.semibold))
            }
            ScrollView {
                Text(model.diagnosisText)
                    .font(.system(.caption, design: .monospaced))
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(12)
            }
            .background(Color(nsColor: .textBackgroundColor))
            .clipShape(RoundedRectangle(cornerRadius: 8))
            HStack {
                Spacer()
                Button("关闭") { model.showDiagnosis = false }
                    .keyboardShortcut(.defaultAction)
            }
        }
        .padding(24)
        .frame(width: 700, height: 500)
    }
}

@MainActor
private final class AppDelegate: NSObject, NSApplicationDelegate {
    private let bridge = BridgeController()
    private lazy var model = BridgeViewModel(bridge: bridge)
    private var window: NSWindow?
    private var statusItem: NSStatusItem!
    private var statusLine = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    private var startStopItem = NSMenuItem(title: "", action: #selector(toggleBridge), keyEquivalent: "")
    private var statusTimer: Timer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildApplicationMenu()
        buildStatusItem()
        createWindowIfNeeded()
        showMainWindow()
        refreshStatus()

        statusTimer = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.refreshStatus()
            }
        }
        DispatchQueue.main.async { [weak self] in
            self?.model.refreshBotConnection()
        }
        acknowledgeLegacyUpdateLaunchIfRequested()
        DispatchQueue.main.async { [weak self] in
            self?.model.startUpdaterAndSynchronizeRuntime()
        }
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        model.checkForUpdatesAfterActivation()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        model.checkForUpdatesAfterActivation()
        showMainWindow()
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    func applicationShouldTerminate(
        _ sender: NSApplication
    ) -> NSApplication.TerminateReply {
        let delayed = model.delayApplicationTerminationForPendingUpdate {
            sender.reply(toApplicationShouldTerminate: true)
        }
        return delayed ? .terminateLater : .terminateNow
    }

    private func createWindowIfNeeded() {
        guard window == nil else { return }
        let hostingController = NSHostingController(rootView: MainView(model: model))
        let newWindow = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 760, height: 540),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        newWindow.title = ProductBrand.name
        newWindow.titleVisibility = .hidden
        newWindow.titlebarAppearsTransparent = false
        newWindow.isReleasedWhenClosed = false
        newWindow.minSize = NSSize(width: 700, height: 500)
        newWindow.contentViewController = hostingController
        newWindow.center()
        newWindow.setFrameAutosaveName("CodexFeishuBridgeMainWindow")
        window = newWindow
    }

    @objc private func showMainWindow() {
        createWindowIfNeeded()
        NSApplication.shared.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
        model.refresh()
    }

    private func buildApplicationMenu() {
        let application = NSApplication.shared
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu(title: ProductBrand.name)
        appMenu.addItem(
            withTitle: "关于 \(ProductBrand.name)",
            action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)),
            keyEquivalent: ""
        )
        appMenu.addItem(.separator())
        appMenu.addItem(
            withTitle: "退出 \(ProductBrand.name)",
            action: #selector(NSApplication.terminate(_:)),
            keyEquivalent: "q"
        )
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(
            withTitle: "撤销",
            action: Selector(("undo:")),
            keyEquivalent: "z"
        )
        let redoItem = editMenu.addItem(
            withTitle: "重做",
            action: Selector(("redo:")),
            keyEquivalent: "z"
        )
        redoItem.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(.separator())
        editMenu.addItem(
            withTitle: "剪切",
            action: #selector(NSText.cut(_:)),
            keyEquivalent: "x"
        )
        editMenu.addItem(
            withTitle: "复制",
            action: #selector(NSText.copy(_:)),
            keyEquivalent: "c"
        )
        editMenu.addItem(
            withTitle: "粘贴",
            action: #selector(NSText.paste(_:)),
            keyEquivalent: "v"
        )
        editMenu.addItem(
            withTitle: "全选",
            action: #selector(NSText.selectAll(_:)),
            keyEquivalent: "a"
        )
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        application.mainMenu = mainMenu
    }

    private func buildStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let image = NSImage(
            systemSymbolName: "arrow.left.arrow.right.circle",
            accessibilityDescription: ProductBrand.name
        ) {
            image.isTemplate = true
            statusItem.button?.image = image
        } else {
            statusItem.button?.title = "↔"
        }
        statusItem.button?.toolTip = ProductBrand.name

        let menu = NSMenu()
        let open = NSMenuItem(title: "打开控制中心", action: #selector(showMainWindow), keyEquivalent: "o")
        open.target = self
        menu.addItem(open)
        menu.addItem(.separator())
        statusLine.isEnabled = false
        menu.addItem(statusLine)
        startStopItem.target = self
        menu.addItem(startStopItem)

        let configure = NSMenuItem(title: "配置…", action: #selector(showConfiguration), keyEquivalent: ",")
        configure.target = self
        menu.addItem(configure)

        let diagnose = NSMenuItem(title: "运行诊断…", action: #selector(showDiagnosis), keyEquivalent: "d")
        diagnose.target = self
        menu.addItem(diagnose)
        menu.addItem(.separator())

        let quit = NSMenuItem(title: "退出 App（桥接保持现状）", action: #selector(quitApp), keyEquivalent: "q")
        quit.target = self
        menu.addItem(quit)
        statusItem.menu = menu
    }

    private func refreshStatus() {
        model.refresh()
        statusLine.title = model.isRunning ? "状态：已开启" : "状态：已关闭"
        startStopItem.title = model.isRunning ? "关闭桥接" : "开启桥接"
    }

    @objc private func toggleBridge() {
        model.toggleBridge()
        refreshStatus()
    }

    @objc private func showConfiguration() {
        showMainWindow()
        model.prepareConfiguration()
    }

    @objc private func showDiagnosis() {
        showMainWindow()
        model.runDiagnosis()
    }

    @objc private func quitApp() {
        NSApplication.shared.terminate(nil)
    }
}

MainActor.assumeIsolated {
    let application = NSApplication.shared
    let delegate = AppDelegate()
    application.delegate = delegate
    application.setActivationPolicy(.regular)
    application.run()
}
