import React from 'react'
import ReactDOM from 'react-dom/client'
import { GeneralChat } from './GeneralChat'
import { GeneralChatApi } from './api'
import { captureGeneralChatToken } from './auth'
import './general.css'
import './standalone.css'

const token = captureGeneralChatToken()
const root = document.getElementById('root')

if (!root) throw new Error('General Chat root element is missing.')

ReactDOM.createRoot(root).render(
  <React.StrictMode>
    {token ? (
      <GeneralChat api={new GeneralChatApi(token)} />
    ) : (
      <main className="gc-auth-expired">
        <div className="gc-brand-mark" aria-hidden="true">✦</div>
        <h1>Open General Chat from your workspace</h1>
        <p>This launch link has expired. Return to your workspace and open General Chat again.</p>
      </main>
    )}
  </React.StrictMode>,
)
