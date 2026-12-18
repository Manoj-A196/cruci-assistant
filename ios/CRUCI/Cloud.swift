import Foundation
import Security

enum Cloud {
    static let host = "cruci.example.invalid"
    static let client = UUID().uuidString
    static let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.httpShouldSetCookies = false
        config.httpCookieStorage = nil
        config.timeoutIntervalForRequest = 105
        return URLSession(configuration: config)
    }()
    private static var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: Bundle.main.bundleIdentifier ?? "CRUCI",
         kSecAttrAccount as String: "cruci.session"]
    }
    static var token: String? {
        var q = query
        q[kSecReturnData as String] = true
        var item: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &item) == errSecSuccess,
              let data = item as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }
    static func save(_ value: String?) throws {
        SecItemDelete(query as CFDictionary)
        guard let value else { return }
        var q = query
        q[kSecValueData as String] = Data(value.utf8)
        q[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        guard SecItemAdd(q as CFDictionary, nil) == errSecSuccess else {
            throw Failure("Could not save sign-in on this device.")
        }
    }
    struct Failure: LocalizedError {
        let errorDescription: String?
        init(_ reason: String) { errorDescription = reason }
    }
    static func request(_ path: String, method: String = "GET",
                        body: [String:String]? = nil) async throws -> [String:Any] {
        var req = URLRequest(url: URL(string:"https://\(host)\(path)")!)
        req.httpMethod = method
        if let body {
            req.httpBody = try JSONEncoder().encode(body)
            req.setValue("application/json", forHTTPHeaderField:"Content-Type")
        }
        if let token { req.setValue("Bearer \(token)", forHTTPHeaderField:"Authorization") }
        let (data, response) = try await session.data(for:req)
        let code = (response as? HTTPURLResponse)?.statusCode ?? 0
        let result = (try? JSONSerialization.jsonObject(with:data)) as? [String:Any]
        guard code == 200, let result else {
            throw Failure(result?["detail"] as? String ?? "CRUCI is unavailable (\(code)). Try again.")
        }
        return result
    }
    static func socket(_ path: String, call: String? = nil) -> URLSessionWebSocketTask {
        var url = URLComponents()
        url.scheme = "wss"
        url.host = host
        url.path = "/ws/" + path
        url.queryItems = [.init(name:"client_id",value:client),.init(name:"device",value:"CRUCI iPhone")]
        if let call { url.queryItems?.append(.init(name:"call_id",value:call)) }
        var request = URLRequest(url:url.url!)
        if let token { request.setValue("Bearer \(token)",forHTTPHeaderField:"Authorization") }
        let task = session.webSocketTask(with:request)
        task.resume()
        return task
    }
}
