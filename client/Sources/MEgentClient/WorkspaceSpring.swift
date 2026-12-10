import Foundation

struct WorkspaceSpring {
    struct Tuning {
        let stiffness: CGFloat
        let damping: CGFloat
    }

    var position: CGFloat = 0
    var velocity: CGFloat = 0

    mutating func advance(toward target: CGFloat, tuning: Tuning, step: CGFloat) {
        let acceleration = tuning.stiffness * (target - position) - tuning.damping * velocity
        velocity += acceleration * step
        position += velocity * step
    }

    func isAtRest(at target: CGFloat, tolerance: CGFloat = 0.05) -> Bool {
        abs(target - position) < tolerance && abs(velocity) < tolerance * 10
    }

    struct FrameClock {
        static let substeps = 4
        private let clock = ContinuousClock()
        private var lastFrame = ContinuousClock.now

        mutating func nextSubstep() -> CGFloat {
            let now = clock.now
            let elapsed = lastFrame.duration(to: now).components
            lastFrame = now
            let seconds = Double(elapsed.seconds) + Double(elapsed.attoseconds) / 1e18
            return CGFloat(min(seconds, 1.0 / 30) / Double(Self.substeps))
        }
    }
}
