pipeline {
    agent { label 'vector-bench' }

    parameters {
        string(name: 'VECTOR_REPO', defaultValue: 'https://github.com/rufatazizzade/vector.git', description: 'Vector git repository URL')
        string(name: 'VECTOR_REF', defaultValue: 'main', description: 'Branch or tag of Vector to benchmark')
        string(name: 'ITERATIONS', defaultValue: '20', description: 'Warm snapshot iterations per page per tool')
        booleanParam(name: 'INCLUDE_LIVE_URLS', defaultValue: true, description: 'Also benchmark live URLs (e.g. pop-in.dev)')
        string(name: 'TOOLS', defaultValue: 'vector,vector-mcp,agent-browser,playwright-mcp', description: 'Comma-separated list of tools to benchmark')
    }

    options {
        timestamps()
        timeout(time: 30, unit: 'MINUTES')
        disableConcurrentBuilds()
    }

    environment {
        PATH = "${env.HOME}/.cargo/bin:${env.HOME}/.local/node/bin:/usr/local/bin:${env.PATH}"
        VECTOR_BIN = "${env.WORKSPACE}/vector-src/target/release/vector"
    }

    stages {
        stage('Checkout Benchmark Suite') {
            steps {
                checkout scm
            }
        }

        stage('Verify Environment') {
            steps {
                sh '''
                    rustc --version
                    cargo --version
                    node --version
                    npm --version
                    which agent-browser || true
                    which playwright-mcp || true
                    which google-chrome chromium chromium-browser || true
                '''
            }
        }

        stage('Build Vector (release)') {
            steps {
                sh '''
                    REPO="${VECTOR_REPO:-https://github.com/rufatazizzade/vector.git}"
                    REF="${VECTOR_REF:-main}"
                    rm -rf vector-src
                    git clone --depth 1 --branch "${REF}" "${REPO}" vector-src
                    cd vector-src
                    cargo build --release -p vector-cli
                    ls -lh target/release/vector
                '''
            }
        }

        stage('Run Benchmarks') {
            steps {
                sh '''
                    ITERS="${ITERATIONS:-20}"
                    SELECTED_TOOLS="${TOOLS:-vector,vector-mcp,agent-browser,playwright-mcp}"
                    LIVE="${INCLUDE_LIVE_URLS:-true}"
                    EXTRA=""
                    if [ "${LIVE}" = "true" ]; then
                        EXTRA="--live-urls https://pop-in.dev/,https://pop-in.dev/signup?accountType=ATTENDEE"
                    fi
                    python3 bench/runner.py \
                        --iterations "${ITERS}" \
                        --tools "${SELECTED_TOOLS}" \
                        --out-dir results \
                        ${EXTRA}
                    cat results/latest.md
                '''
            }
        }
    }

    post {
        always {
            archiveArtifacts artifacts: 'results/*', allowEmptyArchive: true
            junit allowEmptyResults: true, testResults: 'results/junit.xml'
        }
    }
}
