import React from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

const COMPONENTS = {
  a: ({ node, ...props }) => (
    <a {...props} target="_blank" rel="noopener noreferrer" />
  ),
  table: ({ node, children, ...props }) => (
    <div className="md-table-wrap">
      <table {...props}>{children}</table>
    </div>
  ),
}

/**
 * Renderer seguro de Markdown para respuestas del agente:
 * usa `react-markdown` + `remark-gfm` con `skipHtml` y sin `rehype-raw` (sin XSS).
 */
export default function Markdown({ content }) {
  if (!content) return null
  return (
    <div className="md-body">
      <ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml components={COMPONENTS}>
        {String(content)}
      </ReactMarkdown>
    </div>
  )
}
