import Foundation

struct EnrollmentUpdate: Decodable {
    static let saveLine = "save\n"
    static let workerFlag = "--worker"

    enum Phase: String, Decodable { case idle, starting, recording, ready, saving, saved, error }
    var state: Phase
    var seconds: Double?
    var target: Double?
    var level: Double?
    var message: String?
}
