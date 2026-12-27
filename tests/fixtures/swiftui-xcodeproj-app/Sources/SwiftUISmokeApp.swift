import SwiftUI

@main
struct SwiftUISmokeApp: App {
    @State private var tapCount = 0
    private let model = ContentModel(
        title: "SwiftUI Smoke",
        subtitle: "Built zero-secret on Linux"
    )

    var body: some Scene {
        WindowGroup {
            NavigationStack {
                VStack(spacing: 16) {
                    Image("AccentBadge")
                        .resizable()
                        .scaledToFit()
                        .frame(width: 64, height: 64)
                    Text("hello_title")
                        .font(.title2)
                    Text("\(model.subtitle): \(tapCount)")
                        .font(.footnote)
                    Button("Increment") {
                        tapCount += 1
                    }
                }
                .padding()
                .navigationTitle(model.title)
            }
        }
    }
}
