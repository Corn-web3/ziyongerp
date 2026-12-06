import Foundation
import Vision

// Image bytes arrive on stdin. Never pass URLs or arbitrary file names to Vision.
struct Row: Encodable {
    let text: String
    let confidence: Float
    let box: [Int]
}

let data = FileHandle.standardInput.readDataToEndOfFile()
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = false
request.recognitionLanguages = ["zh-Hans", "en-US"]
request.minimumTextHeight = 0.008
do {
    try VNImageRequestHandler(data: data, options: [:]).perform([request])
    let rows: [Row] = (request.results ?? []).compactMap { observation in
        guard let candidate = observation.topCandidates(1).first else { return nil }
        let rect = observation.boundingBox
        let box = [rect.minX, 1 - rect.maxY, rect.maxX, 1 - rect.minY].map {
            min(1000, max(0, Int(($0 * 1000).rounded())))
        }
        return Row(text: candidate.string, confidence: candidate.confidence, box: box)
    }
    FileHandle.standardOutput.write(try JSONEncoder().encode(rows))
} catch {
    exit(1)
}
