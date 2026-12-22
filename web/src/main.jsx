import React from 'react'
import { createRoot } from 'react-dom/client'
import App from './App.jsx'
import './styles.css'
import { keepTablesSteady } from './stableTables'

createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>
)
keepTablesSteady()   // live prices must not make table columns jump (all pages)
