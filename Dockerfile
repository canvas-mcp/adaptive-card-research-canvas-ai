FROM python:3.11-slim

# Install system dependencies and Node.js
RUN apt-get update && \
    apt-get install -y curl build-essential && \
    curl -fsSL https://deb.nodesource.com/setup_20.x | bash - && \
    apt-get install -y nodejs && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy python requirements and install
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the Canvas MCP server and build it
COPY canvas-mcp-server ./canvas-mcp-server
WORKDIR /app/canvas-mcp-server
RUN npm ci && npm run build

# Copy the Adaptive Cards MCP and build it
WORKDIR /app
COPY adaptive-cards-mcp/packages/core ./adaptive-cards-mcp-core
WORKDIR /app/adaptive-cards-mcp-core
RUN npm ci && npm run build

# Link the local adaptive cards tool so npx can find it globally or locally
RUN npm link

# Copy the rest of the application
WORKDIR /app
COPY . .

# Expose Streamlit port
EXPOSE 8501

# Add standard Streamlit execution parameters
# (Ollama should be run on the host or in a separate container)
CMD ["streamlit", "run", "app.py", "--server.port=8501", "--server.address=0.0.0.0"]
